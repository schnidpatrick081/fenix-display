"""MyOwnA320 preview server :8765 — static + AIRAC + WXR + SimConnect live WS."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import math
import os
import re
import select
import socket
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from ctypes import wintypes
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

def _preview_root() -> Path:
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        installed = Path(base) / "MyOwnA320" / "package"
        if (installed / "tools" / "server" / "preview_server.py").is_file():
            return installed
        return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return Path(__file__).resolve().parents[2]


ROOT = _preview_root()
TOOLS = ROOT / "tools"
AIRAC_DB = ROOT / "data" / "airac" / "airac.sqlite"
FENIX_ROOT = Path(r"C:\Users\schmi\Desktop\Display fenix\PackageSources\html_ui")
FENIX_GQL = "http://127.0.0.1:8083/graphql"
FENIX_SIMBRIEF = "http://127.0.0.1:8083/fenix/simbrief"
PORT = int(os.environ.get("PREVIEW_PORT", "8765") or "8765")
# LAN-fähig: Default 0.0.0.0 (Host-PC); Override via PREVIEW_BIND=127.0.0.1
BIND_HOST = os.environ.get("PREVIEW_BIND", "0.0.0.0") or "0.0.0.0"


def _lan_ipv4() -> list[str]:
    """Addresses other PCs on the LAN use. Loopback is omitted."""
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

# Windows default sleep quantum ~15.6 ms → caps WS at ~45 Hz; force 1 ms timer
try:
    import ctypes
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass


def _open_sim_stream(defs, on_packet, accepted=None):
    """One SimConnect definition, pushed every sim frame. No per-variable 10 ms wait."""
    from ctypes import POINTER, c_double, c_float, cast
    from SimConnect import SimConnect
    from SimConnect.Constants import SIMCONNECT_OBJECT_ID_USER, SIMCONNECT_UNUSED
    from SimConnect.Enum import (
        SIMCONNECT_DATA_REQUEST_FLAG,
        SIMCONNECT_DATATYPE,
        SIMCONNECT_PERIOD,
        SIMCONNECT_RECV_ID,
        SIMCONNECT_RECV_SIMOBJECT_DATA,
    )

    class _StreamSim(SimConnect):
        def my_dispatch_proc(self, pData, cbData, pContext):
            try:
                if pData.contents.dwID == SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_SIMOBJECT_DATA:
                    obj = cast(pData, POINTER(SIMCONNECT_RECV_SIMOBJECT_DATA)).contents
                    if int(obj.dwRequestID) == getattr(self, "_sreq", -1):
                        keys = accepted if accepted is not None else defs
                        n = int(obj.dwDefineCount)
                        if n != len(keys):
                            n = max(0, (int(obj.dwSize) - 40) // 8)
                        n = min(n, len(keys))
                        if n:
                            vals = cast(obj.dwData, POINTER(c_double * n)).contents
                            on_packet([float(vals[i]) for i in range(n)])
                        return 0
            except Exception:
                return 0
            return SimConnect.my_dispatch_proc(self, pData, cbData, pContext)

    sm = _StreamSim()
    sm._sreq = -1
    def_id = sm.new_def_id()
    # accepted: only datums SimConnect took, so a rejected LVar cannot shift the rest
    if accepted is not None:
        accepted.clear()
    for item in defs:
        _key, datum, unit = item
        err = sm.dll.AddToDataDefinition(
            sm.hSimConnect, def_id.value, datum, unit,
            SIMCONNECT_DATATYPE.SIMCONNECT_DATATYPE_FLOAT64,
            c_float(0), SIMCONNECT_UNUSED,
        )
        if not sm.IsHR(err, 0):
            print("[live] stream datum failed", datum, err, flush=True)
            continue
        if accepted is not None:
            accepted.append(item)
    req = sm.new_request_id()
    sm._sreq = int(req.value)
    sm.dll.RequestDataOnSimObject(
        sm.hSimConnect, req.value, def_id.value, SIMCONNECT_OBJECT_ID_USER,
        SIMCONNECT_PERIOD.SIMCONNECT_PERIOD_SIM_FRAME,
        SIMCONNECT_DATA_REQUEST_FLAG.SIMCONNECT_DATA_REQUEST_FLAG_DEFAULT,
        0, 0, 0,
    )
    return sm


def _precise_sleep(seconds: float) -> None:
    """Sleep with ~1 ms accuracy (spin the last 1 ms)."""
    if seconds <= 0:
        return
    end = time.perf_counter() + seconds
    if seconds > 0.0015:
        time.sleep(max(0.0, seconds - 0.001))
    while time.perf_counter() < end:
        pass

# Shared live state
_live_lock = threading.Lock()
_live_state: dict[str, Any] = {
    "connected": False,
    "error": "",
    "hz": 0,
    "aircraft": "unknown",
    "ts": 0.0,
    "data": {},
}
_ws_clients: list = []
_ws_clients_lock = threading.Lock()
_traffic_lock = threading.Lock()
_traffic_list: list = []
_net_lock = threading.Lock()
_net_mode = "msfs"
_net_pilots: list = []
_net_error = ""
_net_source = ""
_own_lock = threading.Lock()
_own_ll = (0.0, 0.0)
_NET_POLLER = None


def _set_own(lat: float, lon: float) -> None:
    global _own_ll
    with _own_lock:
        _own_ll = (float(lat), float(lon))


def _net_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "MyOwnA320" / "traffic_network.json"


def _net_load() -> None:
    global _net_mode
    try:
        raw = json.loads(_net_file().read_text(encoding="utf-8"))
    except Exception:
        return
    mode = str((raw or {}).get("mode") or "msfs").lower()
    if mode == "off":
        mode = "msfs"
    if mode in ("msfs", "vatsim", "ivao"):
        with _net_lock:
            _net_mode = mode


def _net_save(mode: str) -> None:
    path = _net_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mode": mode}), encoding="utf-8")


def _net_status_now() -> dict:
    with _net_lock:
        return {
            "ok": True,
            "mode": _net_mode,
            "count": len(_net_pilots),
            "error": _net_error,
            "source": _net_source,
        }


def _set_network_mode(mode: str) -> dict:
    global _net_mode, _net_pilots, _net_error, _net_source
    mode = str(mode or "msfs").lower()
    if mode == "off":
        mode = "msfs"
    if mode not in ("msfs", "vatsim", "ivao"):
        mode = "msfs"
    with _net_lock:
        _net_mode = mode
        if mode == "msfs":
            _net_pilots = []
            _net_error = ""
            _net_source = ""
    _net_save(mode)
    poller = _NET_POLLER
    if poller is not None:
        poller.kick()
    return _net_status_now()


_DCDU_POLLER = None
_dcdu_lock = threading.Lock()
_dcdu_hoppie_lock = threading.Lock()
_dcdu_polled_at = 0.0
_client_lock = threading.Lock()
_dcdu_mode = ""
_dcdu_pref = ""  # user choice on the DCDU tab; ClientWatch must not wipe it
_dcdu_test = False
_clients = {"vatsim": False, "ivao": False, "vatsimApp": "", "ivaoApp": ""}
_dcdu = {
    "callsign": "",
    "logon": "",
    "msgs": [],
    "seq": 1,
    "error": "",
    "link": "",
}
_VRAAS_ENGINE = None


def _vraas_engine():
    # Held back until a later update. Starting it crashes the display process.
    return None
    global _VRAAS_ENGINE
    if _VRAAS_ENGINE is not None:
        return _VRAAS_ENGINE
    try:
        import sys as _sys
        _sys.path.insert(0, str(TOOLS / "vraas"))
        from vraas_engine import VraasEngine  # type: ignore

        from vraas_engine import sample_from_payload  # type: ignore

        def _from_live():
            snap = snapshot_live()
            return sample_from_payload(snap if isinstance(snap, dict) else {})

        _VRAAS_ENGINE = VraasEngine(link=False, speak=False)
        _VRAAS_ENGINE.set_flight_provider(_from_live)
        _VRAAS_ENGINE.start()
    except Exception as exc:
        print("VRAAS:", exc)
        _VRAAS_ENGINE = None
    return _VRAAS_ENGINE


def _vraas_public() -> dict:
    eng = _vraas_engine()
    if eng is None:
        return {"ok": False, "phase": "STANDBY", "message": "engine offline", "runway_id": "—"}
    return eng.status()
_DCDU_KEYS = {
    "WU": ("WILCO", "UNABLE", "STANDBY"),
    "AN": ("AFFIRM", "NEGATIVE"),
    "RO": ("ROGER",),
}
_DCDU_CODE = {
    "WILCO": "WU", "UNABLE": "UN", "STANDBY": "ST",
    "ROGER": "RO", "AFFIRM": "AF", "NEGATIVE": "NE",
}


def _dcdu_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "MyOwnA320" / "dcdu_logon.json"


def _dcdu_load() -> None:
    global _dcdu_mode, _dcdu_pref
    try:
        raw = json.loads(_dcdu_file().read_text(encoding="utf-8"))
    except Exception:
        return
    cs = str((raw or {}).get("callsign") or "").upper()
    code = str((raw or {}).get("logon") or "")
    net = str((raw or {}).get("network") or "").lower()
    with _dcdu_lock:
        if cs:
            _dcdu["callsign"] = cs[:7]
        if code:
            _dcdu["logon"] = code[:32]
    if net in ("vatsim", "ivao"):
        with _client_lock:
            _dcdu_pref = net
            _dcdu_mode = net


def _dcdu_save() -> None:
    with _dcdu_lock:
        payload = {"callsign": _dcdu["callsign"], "logon": _dcdu["logon"]}
    with _client_lock:
        if _dcdu_pref in ("vatsim", "ivao"):
            payload["network"] = _dcdu_pref
        elif _dcdu_mode in ("vatsim", "ivao"):
            payload["network"] = _dcdu_mode
    path = _dcdu_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _dcdu_note_error(text: str) -> None:
    with _dcdu_lock:
        _dcdu["error"] = str(text or "")[:80]
        _dcdu["link"] = "error" if text else ""


def _dcdu_network() -> str:
    if _dcdu_test:
        return "vatsim"
    with _client_lock:
        mode = _dcdu_mode or _dcdu_pref
    return mode if mode in ("vatsim", "ivao") else ""


def _dcdu_public() -> dict:
    mode = _dcdu_network()
    online = mode in ("vatsim", "ivao")
    with _dcdu_lock:
        logged = bool(_dcdu["callsign"] and _dcdu["logon"]) or _dcdu_test
        return {
            "ok": True,
            "network": mode if online else "",
            "logged": logged and online,
            "callsign": _dcdu["callsign"],
            "logon": _dcdu["logon"],
            "error": _dcdu["error"],
            "link": _dcdu["link"] if online else "stby",
            "msgs": [
                {
                    "id": m["id"],
                    "from": m["from"],
                    "time": m["time"],
                    "text": m["text"],
                    "kind": m["kind"],
                    "keys": list(m["keys"]),
                    "answered": m["answered"],
                    "test": bool(m.get("test")),
                }
                for m in _dcdu["msgs"][:16]
            ],
        }


def _dcdu_set_network(mode: str) -> dict:
    global _dcdu_mode, _dcdu_pref
    mode = str(mode or "").lower()
    if mode not in ("vatsim", "ivao", ""):
        mode = ""
    with _client_lock:
        _dcdu_pref = mode
        _dcdu_mode = mode
    _dcdu_save()
    poller = _DCDU_POLLER
    if poller is not None:
        poller.kick()
    return _dcdu_public()


def _dcdu_set_logon(callsign: str, logon: str, network: str | None = None) -> dict:
    cs = "".join(ch for ch in str(callsign or "").upper() if ch.isalnum())[:7]
    code = "".join(ch for ch in str(logon or "") if ch.isalnum())[:32]
    if len(cs) < 2 or len(code) < 2:
        _dcdu_note_error("logon")
        return _dcdu_public()
    with _dcdu_lock:
        _dcdu["callsign"] = cs
        _dcdu["logon"] = code
        _dcdu["error"] = ""
        _dcdu["link"] = ""
    if network is not None:
        _dcdu_set_network(network)
    else:
        _dcdu_save()
    poller = _DCDU_POLLER
    if poller is not None:
        poller.kick()
    return _dcdu_public()


def _hoppie_blocks(text: str) -> list:
    out = []
    i = 0
    n = len(text)
    while i < n:
        a = text.find("{", i)
        if a < 0:
            break
        sp = text.find(" ", a + 1)
        sp2 = text.find(" ", sp + 1) if sp > 0 else -1
        inner = text.find("{", sp2 + 1) if sp2 > 0 else -1
        if sp < 0 or sp2 < 0 or inner < 0:
            break
        depth = 0
        j = inner
        while j < n:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n or text[j] != "}":
            break
        out.append((text[a + 1:sp].strip(), text[sp + 1:sp2].strip().lower(), text[inner + 1:j]))
        i = j + 1
    return out


def _cpdlc_view(packet: str) -> tuple:
    parts = str(packet or "").split("/")
    if len(parts) >= 6 and parts[1].lower() == "data2":
        text = "/".join(parts[5:]).replace("_", " ").strip()
        ra = parts[4].upper()
        return parts[2], text, _DCDU_KEYS.get(ra, ())
    return "", str(packet or "").replace("_", " ").strip(), ()


def _dcdu_poll_once() -> None:
    """One Hoppie session for every PC. A second poll at the same time drops the link."""
    global _dcdu_polled_at
    mode = _dcdu_network()
    if mode not in ("vatsim", "ivao"):
        with _dcdu_lock:
            _dcdu["link"] = "stby"
        return
    with _dcdu_lock:
        logon = _dcdu["logon"]
        cs = _dcdu["callsign"]
    if not logon or not cs:
        with _dcdu_lock:
            _dcdu["link"] = ""
        return
    with _dcdu_hoppie_lock:
        if time.time() - _dcdu_polled_at < 1.2:
            return
        _dcdu_poll_request(logon, cs)
        _dcdu_polled_at = time.time()


def _dcdu_poll_request(logon: str, cs: str) -> None:
    body = urlencode({
        "logon": logon, "from": cs, "to": "SERVER", "type": "poll", "packet": "",
    }).encode("ascii")
    req = urllib.request.Request(
        "https://www.hoppie.nl/acars/system/connect.html",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = resp.read(8000).decode("utf-8", "replace").strip()
    low = raw.lower()
    if low.startswith("error"):
        _dcdu_note_error(raw[5:].strip(" {}")[:80] or "link")
        return
    if not low.startswith("ok"):
        _dcdu_note_error("link")
        return
    added = 0
    now_hm = time.strftime("%H:%M")
    with _dcdu_lock:
        seen = {(m["from"], m["kind"], m.get("packet") or "") for m in _dcdu["msgs"]}
        for sender, kind, packet in _hoppie_blocks(raw):
            key = (sender, kind, packet)
            if key in seen or not sender:
                continue
            min_id, text, keys = _cpdlc_view(packet)
            if not text:
                continue
            _dcdu["msgs"].insert(0, {
                "id": _dcdu["seq"],
                "from": sender[:8],
                "time": now_hm,
                "text": text[:180],
                "kind": "cpdlc" if kind == "cpdlc" else "telex",
                "keys": list(keys),
                "min": min_id,
                "packet": packet,
                "answered": False,
            })
            _dcdu["seq"] += 1
            seen.add(key)
            added += 1
        del _dcdu["msgs"][16:]
        _dcdu["error"] = ""
        _dcdu["link"] = "ok"
    if added:
        print("[dcdu] %s %d" % (_dcdu_network(), added), flush=True)


def _dcdu_test_set(on: bool) -> dict:
    """Inject or clear a local CPDLC sample so the DCDU can be checked without ATC."""
    global _dcdu_test, _dcdu_pref, _dcdu_mode
    if on:
        mode = _dcdu_network()
        if mode not in ("vatsim", "ivao"):
            with _client_lock:
                if _dcdu_pref not in ("vatsim", "ivao"):
                    _dcdu_pref = "vatsim"
                    _dcdu_mode = "vatsim"
        with _dcdu_lock:
            _dcdu_test = True
            _dcdu["msgs"] = [m for m in _dcdu["msgs"] if not m.get("test")]
            _dcdu["msgs"].insert(0, {
                "id": _dcdu["seq"],
                "from": "TEST",
                "time": time.strftime("%H:%M"),
                "text": "CLIMB TO AND MAINTAIN FL340",
                "kind": "cpdlc",
                "keys": ["WILCO", "UNABLE", "STANDBY"],
                "min": "0",
                "packet": "",
                "answered": False,
                "test": True,
            })
            _dcdu["seq"] += 1
            _dcdu["error"] = ""
            _dcdu["link"] = "ok"
        return _dcdu_public()
    with _dcdu_lock:
        _dcdu_test = False
        _dcdu["msgs"] = [m for m in _dcdu["msgs"] if not m.get("test")]
        _dcdu["error"] = ""
    return _dcdu_public()


def _dcdu_check_now() -> dict:
    """Immediate Hoppie poll for the DCDU tab check button."""
    try:
        _dcdu_poll_once()
    except Exception:
        _dcdu_note_error("link")
    out = _dcdu_public()
    out["checked"] = True
    return out


def _dcdu_reply(msg_id: int, word: str) -> dict:
    word = str(word or "").upper()
    code = _DCDU_CODE.get(word)
    with _dcdu_lock:
        msg = next((m for m in _dcdu["msgs"] if m["id"] == int(msg_id)), None)
        logon = _dcdu["logon"]
        cs = _dcdu["callsign"]
        out_min = _dcdu["seq"]
        _dcdu["seq"] = out_min + 1
    if msg is None or not code or not logon or not cs:
        return _dcdu_public()
    if word not in msg["keys"]:
        return _dcdu_public()
    if msg.get("test"):
        with _dcdu_lock:
            msg["answered"] = word
            _dcdu["error"] = ""
            _dcdu["link"] = "ok"
        return _dcdu_public()
    packet = "/data2/%d/%s/%s/%s" % (out_min, msg.get("min") or "0", code, word)
    body = urlencode({
        "logon": logon, "from": cs, "to": msg["from"], "type": "cpdlc", "packet": packet,
    }).encode("ascii")
    req = urllib.request.Request(
        "https://www.hoppie.nl/acars/system/connect.html",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read(500).decode("utf-8", "replace").strip()
    except Exception:
        _dcdu_note_error("link")
        return _dcdu_public()
    if not raw.lower().startswith("ok"):
        _dcdu_note_error(raw[5:].strip(" {}")[:80] or "link")
        return _dcdu_public()
    with _dcdu_lock:
        msg["answered"] = word
        _dcdu["error"] = ""
        _dcdu["link"] = "ok"
    return _dcdu_public()


def _running_exes() -> dict:
    found = {}
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        return found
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
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap:
        return found
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            name = str(entry.szExeFile or "")
            if name:
                found[name.lower()] = name
            ok = kernel.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snap)
    return found


def _read_small(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > 400_000:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _first_match(text: str, patterns: tuple) -> str:
    for pattern in patterns:
        found = re.search(pattern, text, re.I)
        if found:
            return found.group(1).strip()
    return ""


_CS_PATTERNS = (
    r"<LastCallsign>([A-Za-z0-9]{2,7})</LastCallsign>",
    r"<Callsign>([A-Za-z0-9]{2,7})</Callsign>",
    r'"(?:callsign|lastCallsign)"\s*:\s*"([A-Za-z0-9]{2,7})"',
)
_HOPPIE_PATTERNS = (
    r"<HoppieLogonCode>([A-Za-z0-9]{2,32})</HoppieLogonCode>",
    r"<HoppieCode>([A-Za-z0-9]{2,32})</HoppieCode>",
    r"<HoppieLogon>([A-Za-z0-9]{2,32})</HoppieLogon>",
    r'"(?:hoppieLogonCode|hoppieCode|hoppieLogon|logonCode)"\s*:\s*"([A-Za-z0-9]{2,32})"',
)


def _creds_in(paths: tuple) -> tuple:
    callsign = ""
    logon = ""
    for path in paths:
        text = _read_small(path)
        if not text:
            continue
        if not callsign:
            callsign = _first_match(text, _CS_PATTERNS)
        if not logon:
            logon = _first_match(text, _HOPPIE_PATTERNS)
        if callsign and logon:
            break
    return callsign, logon


def _appdata_paths(*parts: str) -> tuple:
    roots = []
    for key in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if base:
            roots.append(Path(base).joinpath(*parts))
    return tuple(roots)


def _scan_network_clients() -> None:
    global _dcdu_mode
    exes = _running_exes()
    vatsim_app = ""
    ivao_app = ""
    for exe, label in (("vpilot.exe", "vPilot"), ("xpilot.exe", "xPilot")):
        if exe in exes:
            vatsim_app = label
            break
    for exe, label in (("altitude.exe", "Altitude"), ("ivap.exe", "IvAp")):
        if exe in exes:
            ivao_app = label
            break
    if not vatsim_app and not ivao_app and ("swift.exe" in exes or "swiftguistd.exe" in exes):
        side, _cs, _code = "", "", ""
        for path in _appdata_paths("org.swift-project"):
            text = _read_small(path / "settings.json")
            found = re.search(r'"network"\s*:\s*"(vatsim|ivao)"', text, re.I)
            if found:
                side = found.group(1).lower()
                break
        if side == "vatsim":
            vatsim_app = "swift"
        elif side == "ivao":
            ivao_app = "swift"
    with _client_lock:
        _clients["vatsim"] = bool(vatsim_app)
        _clients["ivao"] = bool(ivao_app)
        _clients["vatsimApp"] = vatsim_app
        _clients["ivaoApp"] = ivao_app
        pref = _dcdu_pref if _dcdu_pref in ("vatsim", "ivao") else ""
        # Manual choice on the DCDU tab wins. Only fill the gap when nothing is set.
        if pref:
            _dcdu_mode = pref
        elif vatsim_app and not ivao_app:
            _dcdu_mode = "vatsim"
        elif ivao_app and not vatsim_app:
            _dcdu_mode = "ivao"
        elif vatsim_app and ivao_app and _dcdu_mode not in ("vatsim", "ivao"):
            _dcdu_mode = "vatsim"
        mode = _dcdu_mode if _dcdu_mode in ("vatsim", "ivao") else ""
    # Auto-fill Hoppie only when the DCDU tab has no logon yet.
    with _dcdu_lock:
        have = bool(_dcdu["callsign"] and _dcdu["logon"])
    if have or mode not in ("vatsim", "ivao"):
        return
    if mode == "vatsim":
        callsign, logon = _creds_in(_appdata_paths("vPilot", "vPilotConfig.xml") + _appdata_paths("xPilot", "Config.json"))
    else:
        callsign, logon = _creds_in(_appdata_paths("Altitude", "settings.json") + _appdata_paths("IVAO", "Altitude", "config.json"))
    if callsign and logon:
        cs = "".join(ch for ch in callsign.upper() if ch.isalnum())[:7]
        code = "".join(ch for ch in logon if ch.isalnum())[:32]
        if cs and code:
            _dcdu_set_logon(cs, code)


def _net_clients_public() -> dict:
    mode = _dcdu_network()
    with _client_lock:
        vatsim = {"open": bool(_clients["vatsim"]), "app": _clients["vatsimApp"]}
        ivao = {"open": bool(_clients["ivao"]), "app": _clients["ivaoApp"]}
        pref = _dcdu_pref
    dcdu = _dcdu_public()
    return {
        "ok": True,
        "vatsim": vatsim,
        "ivao": ivao,
        "dcdu": {
            "network": mode,
            "pref": pref if pref in ("vatsim", "ivao") else mode,
            "logged": bool(dcdu.get("logged")),
            "link": dcdu.get("link") or "",
            "callsign": dcdu.get("callsign") or "",
            "logon": dcdu.get("logon") or "",
        },
    }


class ClientWatch(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="net-clients")
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                _scan_network_clients()
            except Exception:
                pass
            self._stop.wait(2.0)


class DcduPoller(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="dcdu-link")
        self._stop = threading.Event()
        self._kick = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()

    def kick(self) -> None:
        self._kick.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                _dcdu_poll_once()
            except Exception:
                _dcdu_note_error("link")
            # Hoppie is polled every ~3s (was 10s) so CPDLC feels less delayed.
            self._kick.wait(3.0)
            self._kick.clear()


def _traffic_now() -> list:
    with _traffic_lock:
        sim = list(_traffic_list)
    with _net_lock:
        mode = _net_mode
        pilots = list(_net_pilots)
    if mode not in ("vatsim", "ivao") or not pilots:
        return sim
    with _own_lock:
        olat, olon = _own_ll
    if abs(olat) < 0.2:
        return sim
    near = []
    for p in pilots:
        try:
            lat = float(p["lat"])
            lon = float(p["lon"])
            alt = float(p.get("alt") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        dist = haversine_nm(olat, olon, lat, lon)
        if dist < 0.15 or dist > 80.0:
            continue
        if p.get("ground"):
            continue
        near.append({
            "lat": lat, "lon": lon, "alt": alt,
            "vs": float(p.get("vs") or 0),
            "cs": str(p.get("cs") or "")[:8],
            "_d": dist,
        })
    if not near:
        return sim
    kept = []
    for craft in sim:
        try:
            slat = float(craft["lat"])
            slon = float(craft["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if any(haversine_nm(slat, slon, n["lat"], n["lon"]) < 0.6 for n in near):
            continue
        kept.append(craft)
    near.sort(key=lambda item: item["_d"])
    out = []
    for item in near[:40]:
        row = {"lat": item["lat"], "lon": item["lon"], "alt": item["alt"], "vs": item["vs"]}
        if item["cs"]:
            row["cs"] = item["cs"]
        out.append(row)
    room = 40 - len(out)
    if room > 0:
        out.extend(kept[:room])
    return out
_LINK_PANELS = {
    "pfd": "PFD",
    "nd": "ND",
    "ewd": "Upper ECAM",
    "sd": "Lower ECAM",
    "isis": "ISIS",
    "pfdf": "PFD FO",
    "ndf": "ND FO",
    "efbc": "EFB Captain",
    "efbf": "EFB FO",
    "dcdu": "DCDU",
    "dcduf": "DCDU FO",
}
_LINK_ROLES = (("sim", "Sim-PC"), ("captain", "Captain"), ("fo", "FO"))
_seat_book: dict = {}
_seat_lock = threading.Lock()


def _peer_ip(addr) -> str:
    ip = str(addr or "")
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    if ip in ("::1", "localhost"):
        return "127.0.0.1"
    return ip


def _link_snapshot() -> dict:
    now = time.time()
    with _ws_clients_lock:
        socks = [
            (_peer_ip(getattr(c, "ip", "")), str(getattr(c, "du", "") or ""))
            for c in _ws_clients
        ]
    with _seat_lock:
        book = {k: dict(v) for k, v in _seat_book.items()}
    seats = []
    for role, label in _LINK_ROLES:
        row = book.get(role)
        online = bool(row and now - float(row.get("ts") or 0) < 6.0)
        ip = _peer_ip(row.get("ip")) if row else ""
        panels = []
        if online:
            for du in row.get("panels") or []:
                coupled = any(sip == ip and sdu == du for sip, sdu in socks)
                panels.append({
                    "id": du,
                    "label": _LINK_PANELS.get(du, du),
                    "coupled": coupled,
                })
        seats.append({
            "role": role,
            "label": label,
            "name": (str(row.get("name") or "") if online else ""),
            "online": online,
            "panels": panels,
        })
    return {"ok": True, "seats": seats}

# RMP / ACP control queues (suite → Fenix/MSFS via SimConnect LVars / COM events)
_rmp_cmd_q: list[dict[str, Any]] = []
_rmp_cmd_lock = threading.Lock()
_ECP_KEYS = {
    "ENG": "L:S_ECAM_ENGINE", "BLEED": "L:S_ECAM_BLEED", "PRESS": "L:S_ECAM_CAB_PRESS",
    "ELEC": "L:S_ECAM_ELEC", "HYD": "L:S_ECAM_HYD", "FUEL": "L:S_ECAM_FUEL",
    "APU": "L:S_ECAM_APU", "COND": "L:S_ECAM_COND", "DOOR": "L:S_ECAM_DOOR",
    "WHEEL": "L:S_ECAM_WHEEL", "FCTL": "L:S_ECAM_FCTL", "ALL": "L:S_ECAM_ALL",
    "STS": "L:S_ECAM_STATUS", "RCL": "L:S_ECAM_RCL",
    "CLR_L": "L:S_ECAM_CLR_LEFT", "CLR_R": "L:S_ECAM_CLR_RIGHT",
    "TO": "L:S_ECAM_TO", "EMER": "L:S_ECAM_EMER_CANCEL",
}
_ECP_BRT = {
    "BRT_U": "L:A_DISPLAY_BRIGHTNESS_ECAM_U",
    "BRT_L": "L:A_DISPLAY_BRIGHTNESS_ECAM_L",
}
_ECP_POS = {
    "ATT": "L:S_DISPLAY_ATT_HDG",
    "AIR": "L:S_DISPLAY_AIR_DATA",
    "EIS": "L:S_DISPLAY_EIS_DMC",
    "XFR": "L:S_DISPLAY_ECAM_ND_XFR",
}
# Right (FO) EFIS only. Captain EFIS1 stays on its own path.
_EFIS_R_PULSE = {
    "FD": "L:S_FCU_EFIS2_FD", "LS": "L:S_FCU_EFIS2_LS",
    "CSTR": "L:S_FCU_EFIS2_CSTR", "WPT": "L:S_FCU_EFIS2_WPT",
    "VORD": "L:S_FCU_EFIS2_VORD", "NDB": "L:S_FCU_EFIS2_NDB",
    "ARPT": "L:S_FCU_EFIS2_ARPT", "BARO_STD": "L:S_FCU_EFIS2_BARO_STD",
}
_EFIS_R_POS = {
    "MODE": ("L:S_FCU_EFIS2_ND_MODE", 0, 4),
    "ZOOM": ("L:S_FCU_EFIS2_ND_ZOOM", 0, 5),
    "NAV1": ("L:S_FCU_EFIS2_NAV1", 0, 2),
    "NAV2": ("L:S_FCU_EFIS2_NAV2", 0, 2),
    "BARO_MODE": ("L:S_FCU_EFIS2_BARO_MODE", 0, 1),
}
# ISIS bezel only. The Pi touch page posts these names; nothing else is accepted.
_ISIS_PULSE = {
    "bugs": "L:S_MIP_ISFD_BUGS",
    "ls": "L:S_MIP_ISFD_LS",
    "plus": "L:S_MIP_ISFD_PLUS",
    "minus": "L:S_MIP_ISFD_MINUS",
    "rst": "L:S_MIP_ISFD_RST",
    "baro": "L:S_MIP_ISFD_BARO_BUTTON",
}
_acp_cmd_q: list[dict[str, Any]] = []
_acp_cmd_lock = threading.Lock()

_ACP_TX = ("VHF_1", "VHF_2", "VHF_3", "HF_1", "HF_2", "INT", "CAB", "PA")
_ACP_CHANS = (
    "VHF_1", "VHF_2", "VHF_3", "HF_1", "HF_2", "INT", "CAB",
    "VOR_1", "VOR_2", "MARKER", "ILS", "MLS", "ADF_1", "ADF_2", "PA",
)
_ACP_REC_IND = {
    "VHF_1": "VHF_1", "VHF_2": "VHF_2", "VHF_3": "VHF_3",
    "HF_1": "HF_1", "HF_2": "HF_2", "INT": "INT", "CAB": "CAB",
    "VOR_1": "NAV_1", "VOR_2": "NAV_2", "MARKER": "MARKER", "ILS": "ILS",
    "MLS": "MLS_1", "ADF_1": "ADF_1", "ADF_2": "ADF_2", "PA": "PA",
}

# Fenix MCDU / SimBrief flight plan (polled via Fenix GraphQL gateway :8083)
_fp_lock = threading.Lock()
# MSFS flight-plan file reported by SimConnect RequestSystemState("FlightPlan").
_pln_lock = threading.Lock()
_pln_path = ""
_pln_cache: dict[str, Any] = {"path": "", "mtime": 0.0, "pack": None}
_fp_state: dict[str, Any] = {
    "fpCount": 0,
    "fpOrigin": "",
    "fpDest": "",
    "fpRoute": "",
    "fpActiveIdx": 0,
    "fpLegs": [],
    "fpSource": "",
    "ts": 0.0,
}
# EFB Panel States via GraphQL dataRef control.state.string (Ready / ColdAndDark / …)
_panel_lock = threading.Lock()
_panel_state: dict[str, Any] = {
    "panelState": "",
    "defaultPanelState": "",
    "ts": 0.0,
}
# Instant-aligned panel states (IRS already NAV+aligned, B_* often stay 0 via SimConnect)
_PANEL_IRS_READY = frozenset({
    "ready", "turnaround", "turn-around", "turn_around",
    "taxi", "takeoff", "takeoffready", "takeoff_ready", "boarding",
})


def haversine_nm(lat1, lon1, lat2, lon2):
    r = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


_nav_near_mem = {"key": None, "pack": None}
_sim_fac_lock = threading.Lock()
_sim_fac = {"airports": [], "vors": [], "ndbs": [], "wpts": []}
_nav_pack_lock = threading.Lock()
_nav_pack_live = None
_wxr_lock = threading.Lock()
_wxr_cells: list = []


def _nav_pack_now():
    with _nav_pack_lock:
        return _nav_pack_live


def _wxr_now() -> list:
    with _wxr_lock:
        return list(_wxr_cells)


def _nav_near_pack(lat: float, lon: float, rng: float) -> dict:
    """Airports, VORs and NDBs for the ND filters. Cached until the aircraft moves."""
    rng = max(10.0, min(320.0, float(rng or 40.0)))
    key = (round(lat, 2), round(lon, 2), int(rng))
    if _nav_near_mem.get("key") == key and _nav_near_mem.get("pack"):
        return _nav_near_mem["pack"]
    empty = {"airports": [], "vors": [], "ndbs": [], "wpts": []}
    if not AIRAC_DB.exists():
        return empty
    dlat = rng / 60.0 * 1.15
    dlon = rng / (60.0 * max(0.2, math.cos(math.radians(lat)))) * 1.15
    pack = {"airports": [], "vors": [], "ndbs": [], "wpts": []}
    try:
        con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
        cur = con.cursor()
        for icao, alat, alon, typ in cur.execute(
            "SELECT icao,lat,lon,type FROM airports WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
        ):
            dist = haversine_nm(lat, lon, alat, alon)
            if dist > rng:
                continue
            kind = (typ or "").lower()
            if "closed" in kind or (rng > 20 and ("heli" in kind or "sea" in kind)):
                continue
            if rng >= 80 and "large" not in kind and "medium" not in kind:
                continue
            pack["airports"].append({"icao": icao, "lat": alat, "lon": alon, "dist": round(dist, 1)})
        for ident, typ, nlat, nlon in cur.execute(
            "SELECT ident,type,lat,lon FROM navaids WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
        ):
            dist = haversine_nm(lat, lon, nlat, nlon)
            if dist > rng:
                continue
            item = {"icao": ident, "lat": nlat, "lon": nlon, "dist": round(dist, 1)}
            kind = typ or ""
            if "NDB" in kind:
                pack["ndbs"].append(item)
            else:
                pack["vors"].append(item)
        con.close()
    except Exception:
        return empty
    for name in ("airports", "vors", "ndbs"):
        pack[name].sort(key=lambda x: x["dist"])
    pack["airports"] = pack["airports"][:40]
    pack["vors"] = pack["vors"][:30]
    pack["ndbs"] = pack["ndbs"][:24]
    _nav_near_mem["key"] = key
    _nav_near_mem["pack"] = pack
    return pack


def _sequence_active(legs, alat, alon, seed=0) -> int:
    """TO stays the fix still ahead. The next fix becomes TO only after passing it."""
    n = len(legs or [])
    if n <= 1:
        return 0
    try:
        alat = float(alat)
        alon = float(alon)
    except (TypeError, ValueError):
        return max(0, min(n - 1, int(seed or 0)))
    ahead = []
    passed = []
    for i in range(n - 1):
        try:
            a_lat = float(legs[i]["lat"])
            a_lon = float(legs[i]["lon"])
            b_lat = float(legs[i + 1]["lat"])
            b_lon = float(legs[i + 1]["lon"])
        except (TypeError, ValueError, KeyError):
            continue
        north_b = (b_lat - a_lat) * 60.0
        east_b = (b_lon - a_lon) * 60.0 * math.cos(math.radians(a_lat))
        north_p = (alat - a_lat) * 60.0
        east_p = (alon - a_lon) * 60.0 * math.cos(math.radians(a_lat))
        seg2 = east_b * east_b + north_b * north_b
        if seg2 < 0.01:
            continue
        seg_len = math.sqrt(seg2)
        along = (east_p * east_b + north_p * north_b) / seg_len
        xtk = abs(east_p * north_b - north_p * east_b) / seg_len
        if xtk > 8.0 or along < -0.05 or along > seg_len + 1.2:
            continue
        slot = (xtk, i)
        if along <= seg_len + 0.05:
            ahead.append(slot)
        else:
            passed.append(slot)
    pool = ahead or passed
    if not pool:
        return max(0, min(n - 1, int(seed or 0)))
    _xtk, best_seg = min(pool)
    return max(0, min(n - 1, best_seg + 1))


def gph_to_kgh(gph: float) -> float:
    # Jet-A ~6.7 lb/USG → ~3.04 kg/USG
    return round(float(gph or 0) * 3.04, 0)


_AIRWAY_RE = re.compile(r"^[A-Z]{1,3}\d{1,4}[A-Z]?$")


def _fenix_gql_ref(name: str, timeout: float = 2.5) -> Any:
    body = json.dumps(
        {
            "query": "query($n:String!){ dataRef { dataRef(name:$n){ value } } }",
            "variables": {"n": name},
        }
    ).encode()
    req = urllib.request.Request(
        FENIX_GQL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    try:
        return data["data"]["dataRef"]["dataRef"]["value"]
    except Exception:
        return None


def _fenix_gql_refs(names, timeout: float = 0.8) -> dict[str, Any]:
    """One GraphQL round-trip for several Fenix dataRefs."""
    body = json.dumps(
        {
            "query": "query($n:[String!]!){ dataRef { dataRefs(names:$n){ name value } } }",
            "variables": {"n": list(names)},
        }
    ).encode()
    req = urllib.request.Request(
        FENIX_GQL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    rows = (((data.get("data") or {}).get("dataRef") or {}).get("dataRefs")) or []
    out: dict[str, Any] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("name"):
            out[str(row["name"])] = row.get("value")
    return out


# Indicated EWD/SD numbers. SimConnect TURB ENG EPR and fuel flow are not the Fenix glass.
_FENIX_ENG_REFS = (
    "aircraft.engines.1.epr",
    "aircraft.engines.2.epr",
    "aircraft.engines.1.n1",
    "aircraft.engines.2.n1",
    "aircraft.engines.1.n2",
    "aircraft.engines.2.n2",
    "aircraft.engines.1.ff.kg",
    "aircraft.engines.2.ff.kg",
    "aircraft.engines.1.egt",
    "aircraft.engines.2.egt",
    "aircraft.engines.1.oil.pressure",
    "aircraft.engines.2.oil.pressure",
    "aircraft.engines.1.oil.quantity",
    "aircraft.engines.2.oil.quantity",
    "aircraft.engines.1.oil.temperature",
    "aircraft.engines.2.oil.temperature",
    "aircraft.engines.1.vib",
    "aircraft.engines.2.vib",
    "aircraft.engines.1.eprLimit",
    "aircraft.engines.2.eprLimit",
    "aircraft.engines.limits.epr",
    "aircraft.engines.limits.toga.epr",
    "aircraft.engines.1.fuel.used.kg",
    "aircraft.engines.2.fuel.used.kg",
    "aircraft.engines.1.fuelUsed.kg",
    "aircraft.engines.2.fuelUsed.kg",
    "aircraft.pneumatic.bleed_1.fav",
    "aircraft.pneumatic.bleed_2.fav",
    "aircraft.flightControls.rudder",
)

# Fenix EFB ground services. Cabin value 0 is armed, 1 is disarmed, 2 is open.
_FENIX_DOOR_REFS = (
    "doors.control.d1l", "doors.control.d1r",
    "doors.control.d2l", "doors.control.d2r",
    "doors.cargo.forward", "doors.cargo.aft", "doors.cargo.bulk",
)


_EWD_MSG_JS = Path(
    r"C:\Users\schmi\Desktop\Display fenix\PackageSources\html_ui\Pages\VCockpit\Instruments\A32NX\SystemsHost\index.js"
)
_EWD_COLOR = {
    "1": "amber", "2": "red", "3": "green", "4": "amber",
    "5": "cyan", "6": "magenta", "7": "white",
}
_ewd_table_cache: tuple[dict, dict] | None = None


def _js_unescape(s: str) -> str:
    try:
        return bytes(s, "utf-8").decode("unicode_escape")
    except Exception:
        return s


def _ewd_tables() -> tuple[dict, dict]:
    """FWC message codes from the Fenix/FBW EWD table (code → text)."""
    global _ewd_table_cache
    if _ewd_table_cache is not None:
        return _ewd_table_cache
    messages: dict[str, tuple[str, str]] = {}
    groups: dict[str, str] = {}
    try:
        text = _EWD_MSG_JS.read_text(encoding="utf-8", errors="ignore")
        g0 = text.find("var EwdGroups = {")
        g1 = text.find("var EwdMessages", g0 if g0 >= 0 else 0)
        if g0 >= 0 and g1 > g0:
            for m in re.finditer(r'"((?:\\.|[^"\\])*)"\s*:\s*"((?:\\.|[^"\\])*)"', text[g0:g1]):
                groups[_js_unescape(m.group(1))] = _js_unescape(m.group(2))
        m0 = text.find("var EwdMessages")
        m1 = text.find("var EwdMessageCodeOrder", m0 if m0 >= 0 else 0)
        if m0 >= 0 and m1 > m0:
            chunk = text[m0:m1]
            for m in re.finditer(r'\["(\d+)"\s*,\s*\{([^{}]*)\}\s*\]', chunk):
                body = m.group(2)
                gm = re.search(r'group:\s*"((?:\\.|[^"\\])*)"', body)
                tm = re.search(r'text:\s*"((?:\\.|[^"\\])*)"', body)
                messages[m.group(1)] = (
                    _js_unescape(gm.group(1)) if gm else "",
                    _js_unescape(tm.group(1)) if tm else "",
                )
    except Exception as e:
        print("[ewd] message table:", e, flush=True)
    _ewd_table_cache = (messages, groups)
    print("[ewd] message table", len(messages), "codes,", len(groups), "groups", flush=True)
    return _ewd_table_cache


def _fwc_plain(raw: str, default_color: str) -> tuple[str, str, bool]:
    color = default_color
    m = re.search(r"\x1b<(\d)m", raw or "")
    if m:
        color = _EWD_COLOR.get(m.group(1), default_color)
    underline = "\x1b4m" in (raw or "")
    plain = re.sub(r"\x1b[^m]*m", "", raw or "")
    return plain, color, underline


def _format_ewd_codes(codes, default_color: str, limit: int = 7) -> list[dict]:
    messages, groups = _ewd_tables()
    rows: list[dict] = []
    prev = None
    for code in codes:
        try:
            ival = int(code or 0)
        except (TypeError, ValueError):
            ival = 0
        key = f"{ival:09d}" if ival else ""
        msg = messages.get(key) if key else None
        if not msg:
            prev = None
            if ival:
                rows.append({"text": key, "color": default_color, "indent": False, "underline": False})
            continue
        group, text = msg
        raw = text
        if group:
            graw = groups.get(group, "")
            if prev == group:
                title, _, _ = _fwc_plain(graw, default_color)
                raw = (" " * len(title)) + text
            else:
                raw = (graw or "") + text
            prev = group
        else:
            prev = None
        plain, color, under = _fwc_plain(raw, default_color)
        if plain.strip():
            rows.append({
                "text": plain.rstrip(),
                "color": color,
                "indent": plain.startswith(" "),
                "underline": under,
            })
    return rows[:limit]


def _isis_indicated_alt(data: dict, isis_qnh: float, isis_std: bool) -> float:
    """ISIS altitude follows the ISIS baro, not the captain's FCU baro.

    Fenix drum: PFD 1380 ft at 1026 hPa, ISIS 0520 ft at 994 hPa.
    That is 27 ft per hPa. 29.53 ft/hPa put the ISIS about 150 ft too low.
    """
    try:
        base = float(data.get("alt") or 0.0)
    except (TypeError, ValueError):
        base = 0.0
    try:
        pfd = float(data.get("qnh") or 1013.25)
    except (TypeError, ValueError):
        pfd = 1013.25
    if data.get("std") or not (800.0 <= pfd <= 1100.0):
        pfd = 1013.25
    isis = 1013.25 if isis_std else float(isis_qnh or 1013.25)
    if not (800.0 <= isis <= 1100.0):
        isis = 1013.25
    # Integer hPa only — a 0.2 hPa wobble was stepping the drum by several feet.
    return round(base + (round(isis) - round(pfd)) * 27.0)


def _read_ewd_codes(cache: dict, side: str):
    codes = []
    any_nz = False
    for i in range(1, 8):
        val = 0
        for name in (
            f"L:A32NX_Ewd_LOWER_{side}_LINE_{i}",
            f"L:A32NX_EWD_LOWER_{side}_LINE_{i}",
        ):
            v = cache.get(name)
            if v is None:
                continue
            try:
                iv = int(round(float(v)))
            except (TypeError, ValueError):
                continue
            if iv:
                val = iv
                break
        if val:
            any_nz = True
        codes.append(val)
    return codes if any_nz else None


def _airac_lookup(ident: str, near: tuple[float, float] | None = None) -> dict | None:
    if not AIRAC_DB.exists() or not ident:
        return None
    try:
        con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
        cur = con.cursor()
        apt = cur.execute(
            "SELECT icao,lat,lon FROM airports WHERE icao=?", (ident,)
        ).fetchone()
        if apt:
            con.close()
            return {"ident": apt[0], "lat": float(apt[1]), "lon": float(apt[2]), "kind": "airport"}
        rows = cur.execute(
            "SELECT ident,lat,lon,type FROM navaids WHERE ident=?", (ident,)
        ).fetchall()
        con.close()
        if not rows:
            return None
        if near and len(rows) > 1:
            alat, alon = near
            rows = sorted(rows, key=lambda r: (r[1] - alat) ** 2 + (r[2] - alon) ** 2)
        r = rows[0]
        return {"ident": r[0], "lat": float(r[1]), "lon": float(r[2]), "kind": str(r[3] or "navaid")}
    except Exception:
        return None


def _is_pure_airway(tok: str) -> bool:
    """Z1, T125, L608, UL607, UN869. Not a terminal fix such as ZH580 or CI14."""
    t = (tok or "").upper()
    if re.fullmatch(r"[A-Z]\d{1,3}", t):
        return True
    if re.fullmatch(r"U[A-Z]\d{1,3}", t):
        return True
    return False


def _is_proc_name(tok: str) -> bool:
    """SID/STAR names such as DEGE5L and REUT5A. They are not ND fixes."""
    return re.fullmatch(r"[A-Z]{3,5}\d[A-Z]", (tok or "").upper()) is not None


def _is_airway_or_proc(tok: str) -> bool:
    if tok in ("DCT", "DIRECT", "SID", "STAR", "INTC"):
        return True
    if _is_pure_airway(tok) or _is_proc_name(tok):
        return True
    # Airway / SID-STAR tokens contain digits (Z1, T125, DEGE2Y) — keep pure-alpha / ICAO
    if any(ch.isdigit() for ch in tok) and not (len(tok) == 4 and tok.isalpha()):
        return True
    return False


def _is_discontinuity_tok(tok: str) -> bool:
    t = (tok or "").upper().replace("-", " ")
    # DCT is a direct leg. A real gap is only an F-PLN discontinuity.
    return t in (
        "DISCONTINUITY", "F-PLN DISCONTINUITY", "FPLN DISCONTINUITY",
        "MANUAL", "INTC", "VECTORS", "HDG",
    )


def _strip_runway_tok(tok: str) -> str:
    """LSZH/28 → LSZH (keep airport; runway is not a separate ND fix)."""
    if "/" in tok:
        return tok.split("/", 1)[0].strip().upper()
    return tok


def _simbrief_fix_map() -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        with urllib.request.urlopen(FENIX_SIMBRIEF, timeout=4) as resp:
            sb = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return out
    fixes = ((sb.get("navlog") or {}).get("fix")) or []
    if not isinstance(fixes, list):
        return out
    for f in fixes:
        try:
            ident = str(f.get("ident") or "").strip().upper()
            if not ident:
                continue
            lat = float(f.get("pos_lat"))
            lon = float(f.get("pos_long"))
            via = str(f.get("via_airway") or "").strip().upper()
            is_sid = int(f.get("is_sid_star") or 0) == 1
            kind = str(f.get("type") or "wpt")
            out[ident] = {
                "ident": ident,
                "lat": lat,
                "lon": lon,
                "kind": kind,
                "alt": float(f.get("altitude_feet") or 0),
                "spd": float(f.get("ind_airspeed") or 0),
                "via": via,
                "isSidStar": is_sid,
            }
        except Exception:
            continue
    # stash ordered list for SID/STAR expansion (coords + procedure meta)
    ordered = []
    for f in fixes:
        try:
            ident = str(f.get("ident") or "").strip().upper()
            if ident in out:
                ordered.append(dict(out[ident]))
        except Exception:
            pass
    if ordered:
        out["__ordered__"] = ordered  # type: ignore
        try:
            out["__od__"] = (  # type: ignore
                str((sb.get("origin") or {}).get("icao_code") or "").upper(),
                str((sb.get("destination") or {}).get("icao_code") or "").upper(),
            )
            out["__rwy__"] = (  # type: ignore
                str((sb.get("origin") or {}).get("plan_rwy") or "").upper(),
                str((sb.get("destination") or {}).get("plan_rwy") or "").upper(),
            )
            gen = sb.get("general") if isinstance(sb.get("general"), dict) else {}
            out["__route__"] = str((gen or {}).get("route") or "").upper()  # type: ignore
        except Exception:
            pass
    return out


def _leg_dict(w: dict, *, leg_type: str = "ENROUTE", disc_before: bool = False) -> dict:
    return {
        "ident": w["ident"],
        "lat": float(w["lat"]),
        "lon": float(w["lon"]),
        "kind": w.get("kind") or "wpt",
        "alt": float(w.get("alt") or 0),
        "altCstr": float(w.get("alt") or 0),
        "spdCstr": float(w.get("spd") or 0),
        "legType": leg_type,
        "status": "LEG",
        "discAfter": False,
        "discBefore": disc_before,
    }


def _classify_sb_leg(w: dict, near_end: bool) -> str:
    kind = str(w.get("kind") or "").lower()
    if kind in ("apt", "airport"):
        return "AIRPORT"
    if kind in ("ltlg",):
        return "ENROUTE"
    if w.get("isSidStar"):
        return "APPR" if near_end else "SID"
    via = str(w.get("via") or "")
    if via.startswith("REUT") or via.endswith("W") and near_end:
        return "STAR"
    return "ENROUTE"


def _sb_index_for(
    leg: dict, idx_of: dict[str, int], origin: str, dest: str, ordered: list[dict] | None = None
) -> int | None:
    """Map spine leg → SimBrief navlog index (RWY/AIRPORT → O/D)."""
    ident = str(leg.get("ident") or "")
    if ident in idx_of:
        return idx_of[ident]
    lt = str(leg.get("legType") or "")
    if lt == "RWY" or ident.startswith("RW"):
        # Arrival runway sits on the destination, even when the origin
        # airport itself is not a navlog fix.
        if ordered and dest in idx_of:
            try:
                dfix = ordered[idx_of[dest]]
                if haversine_nm(
                    float(leg["lat"]), float(leg["lon"]),
                    float(dfix["lat"]), float(dfix["lon"]),
                ) < 3.0:
                    return idx_of[dest]
            except (TypeError, ValueError, KeyError):
                pass
        if origin in idx_of:
            return idx_of[origin]
        return -1  # before first SB fix → expand from start
    if lt == "AIRPORT":
        if ident == origin or (origin and ident.startswith(origin[:4])):
            return idx_of.get(origin, -1)
        if ident == dest:
            return idx_of.get(dest, len(idx_of))
    return None


def _expand_spine_with_simbrief(
    spine: list[dict], ordered: list[dict], origin: str, dest: str
) -> list[dict]:
    """Insert SimBrief SID/STAR/enroute fixes between Fenix spine waypoints (additive)."""
    if not ordered or len(spine) < 2:
        return spine
    # index SB fixes by ident (last occurrence wins for duplicates)
    idx_of: dict[str, int] = {}
    for i, w in enumerate(ordered):
        idx_of[w["ident"]] = i
    out: list[dict] = []
    for si, cur in enumerate(spine):
        if si == 0:
            out.append(cur)
            continue
        prev = spine[si - 1]
        ia = _sb_index_for(prev, idx_of, origin, dest, ordered)
        ib = _sb_index_for(cur, idx_of, origin, dest, ordered)
        if ia is None or ib is None or ib <= ia:
            if out and out[-1]["ident"] == cur["ident"]:
                continue
            out.append(cur)
            continue
        # last spine segment = arrival side (STAR/APPR); earlier = SID/enroute
        arrival_seg = si == len(spine) - 1 and len(spine) > 2
        for j in range(ia + 1, ib):
            w = ordered[j]
            if out and out[-1]["ident"] == w["ident"]:
                continue
            lt = _classify_sb_leg(w, near_end=arrival_seg or (j > len(ordered) * 0.6))
            out.append(_leg_dict(w, leg_type=lt))
        if out and out[-1]["ident"] == cur["ident"]:
            continue
        out.append(cur)
    if dest and (not out or out[-1]["ident"] != dest):
        w = next((x for x in ordered if x["ident"] == dest), None)
        if w:
            out.append(_leg_dict(w, leg_type="AIRPORT"))
    return out


def _note_msfs_pln_path(raw) -> None:
    """Store the active MSFS .pln path. Empty when the sim has no loaded plan."""
    global _pln_path
    try:
        path = raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    except Exception:
        path = ""
    path = path.strip("\x00").strip()
    with _pln_lock:
        _pln_path = path


def _parse_world_position(text: str):
    """MSFS WorldPosition → (lat, lon). Degrees-minutes-seconds or decimal."""
    t = (text or "").strip()
    m = re.match(
        r"([NS])\s*(\d+)[°\s]+(\d+)['\s]+([\d.]+)\s*[\"″]?\s*,\s*"
        r"([EW])\s*(\d+)[°\s]+(\d+)['\s]+([\d.]+)",
        t, re.I,
    )
    if m:
        lat = float(m.group(2)) + float(m.group(3)) / 60.0 + float(m.group(4)) / 3600.0
        lon = float(m.group(6)) + float(m.group(7)) / 60.0 + float(m.group(8)) / 3600.0
        if m.group(1).upper() == "S":
            lat = -lat
        if m.group(5).upper() == "W":
            lon = -lon
        return lat, lon
    m = re.match(r"([NS])\s*([\d.]+)\s*,\s*([EW])\s*([\d.]+)", t, re.I)
    if not m:
        return None
    lat = float(m.group(2))
    lon = float(m.group(4))
    if m.group(1).upper() == "S":
        lat = -lat
    if m.group(3).upper() == "W":
        lon = -lon
    return lat, lon


def _pln_altitude(body: str) -> float:
    found = re.search(r"<Altitude1>\s*([^<]+)\s*</Altitude1>", body or "", re.I)
    if not found:
        return 0.0
    try:
        return float(found.group(1))
    except ValueError:
        return 0.0


def _token_cstr(tok_raw: str):
    """FIX/N0450F240 → altitude feet and speed knots. A runway suffix stays zero."""
    if "/" not in (tok_raw or ""):
        return 0.0, 0.0
    rest = tok_raw.split("/", 1)[1].strip().upper()
    match = re.fullmatch(r"(?:N(\d{3,4}))?(?:F(\d{3})|A(\d{3}))?", rest)
    if not match or (match.group(1) is None and match.group(2) is None and match.group(3) is None):
        return 0.0, 0.0
    speed = float(match.group(1) or 0)
    alt = float(match.group(2) or match.group(3) or 0) * 100.0
    return alt, speed


def _msfs_pln_pack() -> dict:
    """Every ATCWaypoint in the loaded MSFS plan that already has coordinates."""
    empty = {"origin": "", "dest": "", "legs": [], "by_ident": {}}
    with _pln_lock:
        path = _pln_path
        cached = _pln_cache
    if not path or not os.path.isfile(path):
        return empty
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return empty
    if cached.get("path") == path and cached.get("mtime") == mtime and cached.get("pack"):
        return cached["pack"]
    try:
        text = open(path, "r", encoding="utf-8", errors="ignore").read()
    except OSError:
        return empty

    def _tag(name: str) -> str:
        found = re.search(r"<" + name + r">\s*([^<]+)\s*</" + name + r">", text, re.I)
        return found.group(1).strip().upper() if found else ""

    legs: list[dict] = []
    by_ident: dict[str, dict] = {}
    for block in re.finditer(
        r'<ATCWaypoint\s+id="([^"]+)"[^>]*>(.*?)</ATCWaypoint>', text, re.I | re.S
    ):
        ident = block.group(1).strip().upper()
        body = block.group(2)
        wm = re.search(r"<WorldPosition>\s*([^<]+)\s*</WorldPosition>", body, re.I)
        if not ident or not wm:
            continue
        ll = _parse_world_position(wm.group(1))
        if not ll:
            continue
        lat, lon = ll
        if not (math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180):
            continue
        kind_m = re.search(r"<ATCWaypointType>\s*([^<]+)\s*</ATCWaypointType>", body, re.I)
        w = {
            "ident": ident,
            "lat": lat,
            "lon": lon,
            "kind": (kind_m.group(1).strip().lower() if kind_m else "wpt"),
            "alt": _pln_altitude(body),
        }
        legs.append(w)
        by_ident[ident] = w
    pack = {
        "origin": _tag("DepartureID"),
        "dest": _tag("DestinationID"),
        "legs": legs,
        "by_ident": by_ident,
    }
    with _pln_lock:
        _pln_cache["path"] = path
        _pln_cache["mtime"] = mtime
        _pln_cache["pack"] = pack
    return pack


def _coord_lookup(tok: str, near, sb_lookup: dict | None, pln_by_ident: dict | None) -> dict | None:
    """Coordinates already on the plan win. Nav DB is only the last fallback."""
    for src in (pln_by_ident, sb_lookup):
        hit = (src or {}).get(tok)
        if not hit:
            continue
        try:
            lat = float(hit["lat"])
            lon = float(hit["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180:
            return hit
    return _airac_lookup(tok, near)


def _pln_route_legs(pack, origin: str, dest: str, spine: list[dict], skipped_procs: list[str], sb_route_toks: list[str]) -> list[dict] | None:
    """Full MSFS plan when it is this flight and already contains every resolved fix."""
    raw = list((pack or {}).get("legs") or [])
    if len(raw) < 2:
        return None
    po = str((pack or {}).get("origin") or "")
    pd = str((pack or {}).get("dest") or "")
    if origin and po and po != origin:
        return None
    if dest and pd and pd != dest:
        return None
    # A procedure the MCDU just selected that is not this OFP: do not paste the old plan.
    for proc in skipped_procs or []:
        if sb_route_toks and proc not in sb_route_toks:
            return None
    idents = [w["ident"] for w in raw]
    pos = 0
    for leg in spine or []:
        ident = str(leg.get("ident") or "")
        if not ident or ident.startswith("RW"):
            continue
        found = None
        for i in range(pos, len(idents)):
            if idents[i] == ident:
                found = i
                break
        if found is None:
            return None
        pos = found + 1
    out: list[dict] = []
    for w in raw:
        lt = "AIRPORT" if w["ident"] in (origin, dest) else "ENROUTE"
        if out and out[-1]["ident"] == w["ident"]:
            continue
        out.append(_leg_dict(w, leg_type=lt))
    return out or None


def build_fenix_flightplan(origin=None, dest=None, route=None) -> dict[str, Any]:
    """Fenix GraphQL route string + additive SimBrief expansion for SID/STAR/APPR legs.

    GraphQL only exposes origin/destination/route (no legs/tmpy/ewd buffers).
    Pass origin/dest/route to skip a second HTTP round-trip.
    """
    if origin is None and dest is None and route is None:
        try:
            refs = _fenix_gql_refs(
                ["aircraft.fms.origin", "aircraft.fms.destination", "aircraft.fms.route"]
            )
        except Exception:
            return {"fpCount": 0, "fpLegs": [], "fpTmpyLegs": [], "fpSource": "fenix-offline"}
        origin = str((refs or {}).get("aircraft.fms.origin") or "").strip().upper()
        dest = str((refs or {}).get("aircraft.fms.destination") or "").strip().upper()
        route = str((refs or {}).get("aircraft.fms.route") or "").strip().upper()
    else:
        origin = str(origin or "").strip().upper()
        dest = str(dest or "").strip().upper()
        route = str(route or "").strip().upper()

    if not origin and not dest and not route:
        return {
            "fpCount": 0, "fpLegs": [], "fpLegsExact": [], "fpTmpyLegs": [],
            "fpOrigin": "", "fpDest": "", "fpRoute": "", "fpSource": "empty",
            "fpActiveIdx": 0, "fpActiveIdxExact": 0,
        }

    sb_map = _simbrief_fix_map()
    ordered = list(sb_map.get("__ordered__") or [])  # type: ignore
    od = sb_map.get("__od__")  # type: ignore
    rwy_pair = sb_map.get("__rwy__") or ("", "")  # type: ignore
    # Stale OFP for another city pair must not supply coordinates.
    sb_od_ok = (
        isinstance(od, tuple)
        and (not origin or od[0] == origin)
        and (not dest or od[1] == dest)
    )
    if not sb_od_ok:
        ordered = []
    fix_lookup = sb_map if sb_od_ok else {}
    pln_pack = _msfs_pln_pack()
    pln_by_ident = pln_pack.get("by_ident") or {}
    skipped_procs: list[str] = []

    tokens_raw = [t for t in route.replace(".", " ").split() if t]
    tokens = [_strip_runway_tok(t) for t in tokens_raw]

    # Fenix INIT only (FROM/TO) → no ND route
    core_toks = [
        t for t in tokens
        if t not in (origin, dest)
        and not _is_airway_or_proc(t)
        and not _is_discontinuity_tok(t)
    ]
    od_only = (not core_toks) and bool(origin or dest) and (
        not tokens_raw
        or all(
            _strip_runway_tok(t) in (origin, dest) or _is_discontinuity_tok(t)
            for t in tokens_raw
        )
    )

    legs: list[dict] = []
    source = "fms-route"
    # additive: TMPY not exposed by Fenix GraphQL dataRef — keep empty slot
    tmpy_legs: list[dict] = []
    spine: list[dict] = []

    if od_only:
        source = "fms-od-only"
    else:
        if origin and (not tokens or tokens[0] != origin):
            tokens = [origin] + tokens
            tokens_raw = [origin] + tokens_raw
        if dest and (not tokens or tokens[-1] != dest):
            tokens = tokens + [dest]
            tokens_raw = tokens_raw + [dest]

        near = None
        pending_disc = False
        skipped_procs: list[str] = []
        spine: list[dict] = []
        for tok_raw, tok in zip(tokens_raw, tokens):
            if _is_discontinuity_tok(tok_raw) or tok_raw.upper() in ("MANUAL",):
                if spine:
                    spine[-1]["discAfter"] = True
                pending_disc = True
                continue
            # DCT is a direct, not a gap and not a fix.
            if tok_raw.upper() in ("DCT", "DIRECT"):
                continue
            # An airway or SID/STAR name is not a fix. Z1 is also a navaid in
            # Canada; looking it up drew the LSZH–EDDS line across the Atlantic.
            if _is_pure_airway(tok_raw) or _is_proc_name(tok_raw):
                skipped_procs.append(tok_raw.upper())
                continue
            alt_c, spd_c = _token_cstr(tok_raw)
            is_rwy = ("/" in tok_raw) and alt_c <= 0 and spd_c <= 0
            # Flight-plan coordinates (SimBrief navlog) before the local DB.
            # A fix such as CI14 is drawn when the plan carries lat/lon,
            # even if the ident is not in the navaid table.
            w = None if is_rwy else _coord_lookup(tok, near, fix_lookup, pln_by_ident)
            if (not is_rwy) and not w and _is_airway_or_proc(tok_raw):
                skipped_procs.append(tok_raw.upper())
                continue
            if is_rwy:
                w = _coord_lookup(tok, near, fix_lookup, pln_by_ident)
            if not w:
                if spine:
                    spine[-1]["discAfter"] = True
                pending_disc = True
                continue
            if spine and spine[-1]["ident"] == w["ident"] and not is_rwy:
                continue
            leg_type = "ENROUTE"
            if is_rwy:
                rwy = tok_raw.split("/", 1)[1].strip().upper()
                leg = _leg_dict(
                    {"ident": "RW" + rwy, "lat": w["lat"], "lon": w["lon"], "kind": "rwy", "alt": w.get("alt") or 0},
                    leg_type="RWY",
                    disc_before=bool(pending_disc and spine),
                )
            else:
                if tok == origin:
                    leg_type = "AIRPORT"
                elif tok == dest:
                    leg_type = "AIRPORT"
                leg = _leg_dict(w, leg_type=leg_type, disc_before=bool(pending_disc and spine))
                if alt_c > 1:
                    leg["alt"] = alt_c
                    leg["altCstr"] = alt_c
                if spd_c > 1:
                    leg["spdCstr"] = spd_c
            if pending_disc and spine:
                spine[-1]["discAfter"] = True
            spine.append(leg)
            pending_disc = False
            near = (float(leg["lat"]), float(leg["lon"]))

        # Additive: expand SID/STAR/APPR between spine using SimBrief ordered navlog
        # ONLY when the OFP is this Fenix route. Same city pair with another
        # SID, STAR or runway must not replace DEGE4H / REUT5A / ILS 07.
        sb_route_toks = str(sb_map.get("__route__") or "").split()
        sb_rwy = sb_map.get("__rwy__") or ("", "")
        # Procedures that did not resolve to a fix. Runway tokens are not procedures.
        fenix_procs = list(skipped_procs)
        fenix_dep_rwy = ""
        fenix_arr_rwy = ""
        for raw in tokens_raw:
            if "/" not in raw:
                continue
            apt, rwy = raw.upper().split("/", 1)
            digits = "".join(ch for ch in rwy if ch.isdigit())
            if apt == origin:
                fenix_dep_rwy = digits
            elif apt == dest:
                fenix_arr_rwy = digits
        # Any city pair. No procedure token still expands the OFP fixes.
        # A procedure that is not in this OFP blocks the paste.
        ofp_same = all(p in sb_route_toks for p in fenix_procs)
        if fenix_dep_rwy and sb_rwy[0] and fenix_dep_rwy != "".join(ch for ch in str(sb_rwy[0]) if ch.isdigit()):
            ofp_same = False
        if fenix_arr_rwy and sb_rwy[1] and fenix_arr_rwy != "".join(ch for ch in str(sb_rwy[1]) if ch.isdigit()):
            ofp_same = False
        if (
            ofp_same
            and ordered
            and isinstance(od, tuple)
            and od[0] == origin
            and od[1] == dest
            and len(spine) >= 2
        ):
            legs = _expand_spine_with_simbrief(spine, ordered, origin, dest)
            source = "fms-exact+sidstar"
            # ensure departure runway present if Fenix/SB has it
            dep_rwy = ""
            for tr in tokens_raw:
                if "/" in tr and _strip_runway_tok(tr) == origin:
                    dep_rwy = tr.split("/", 1)[1].strip().upper()
                    break
            if not dep_rwy and rwy_pair and rwy_pair[0]:
                dep_rwy = str(rwy_pair[0])
            if dep_rwy and legs and not any(x.get("legType") == "RWY" for x in legs[:3]):
                apt = _coord_lookup(origin, None, fix_lookup, pln_by_ident)
                if apt:
                    legs.insert(
                        1 if legs[0]["ident"] == origin else 0,
                        _leg_dict(
                            {"ident": "RW" + dep_rwy, "lat": apt["lat"], "lon": apt["lon"], "kind": "rwy", "alt": apt.get("alt") or 0},
                            leg_type="RWY",
                        ),
                    )
        else:
            legs = spine
            source = "fms-exact+coords" if sb_map else "fms-exact+airac"

    # Live MSFS plan: every waypoint that already has coordinates, in file order.
    sb_route_toks_all = str(sb_map.get("__route__") or "").split() if sb_od_ok else []
    pln_legs = _pln_route_legs(pln_pack, origin, dest, spine, skipped_procs, sb_route_toks_all)
    if pln_legs:
        legs = pln_legs
        source = "msfs-pln"
    # Same coordinate sequence on both lists so a short spine cannot hide a fix.
    legs_exact = [dict(x) for x in legs] if legs else (list(spine) if (not od_only and spine) else [])

    active = 1 if len(legs) > 1 else 0
    for i, leg in enumerate(legs):
        if i < active:
            leg["status"] = "FROM"
        elif i == active:
            leg["status"] = "TO"
        else:
            leg["status"] = "LEG"

    return {
        "fpCount": len(legs),
        "fpOrigin": origin,
        "fpDest": dest,
        "fpRoute": route,
        "fpActiveIdx": active,
        "fpLegs": legs,
        "fpLegsExact": legs_exact,
        "fpTmpyLegs": tmpy_legs,
        "fpSource": source,
        "ts": time.time(),
    }


def _cache_num(cache, key: str, fallback=0.0) -> float:
    """Read a knob. 0 is OFF, so a missing value must not be confused with it."""
    if isinstance(cache, dict) and key in cache and cache[key] is not None:
        try:
            return float(cache[key])
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(0 if fallback is None else fallback)
    except (TypeError, ValueError):
        return 0.0


def _panel_state_is_cold(name: str) -> bool:
    key = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    return key in ("coldanddark", "colddark", "cold")


def _panel_state_is_irs_ready(name: str) -> bool:
    key = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    if not key or key in ("coldanddark", "colddark", "cold"):
        return False
    if key in _PANEL_IRS_READY:
        return True
    # Fenix sometimes returns "Ready " / "Turn Around" variants
    return key.startswith("ready") or "turnaround" in key or key.endswith("ready")


def get_fenix_panel_state() -> str:
    with _panel_lock:
        return str(_panel_state.get("panelState") or "")


_MCDU_CMD = set("acgklmrswy")
_MCDU_SKIP = {
    "FROM", "TIME", "SPD", "ALT", "UTC", "DIS", "DEST", "TMPY", "FPLN",
    "BRG", "TRK", "DIST", "EFOB", "WPT", "HOLD", "PPOS", "DISCON",
    "THEN", "INTC", "PLAN", "SEC", "DIR", "VIA", "COST", "INDEX",
    "RETURN", "NEXT", "PAGE", "AIR", "PORT", "FIX", "APP", "SID", "STAR",
    "CRS", "HDG", "NM", "TO", "VS", "FL", "CST", "RTE", "OVFY",
}
_mcdu_lock = threading.Lock()
_mcdu_page = {
    "fpln": False,
    "focus": "",
    "idents": [],
    "title": "",
    "up1": 0.0,
    "dn1": 0.0,
    "up2": 0.0,
    "dn2": 0.0,
}
_mcdu_fix_cache: dict[str, dict | None] = {}


def _mcdu_visible(raw: str) -> str:
    """Drop Fenix lowercase color/size commands. Waypoint names stay uppercase."""
    return "".join(ch for ch in (raw or "") if ch not in _MCDU_CMD)


def _mcdu_idents(text: str) -> list[str]:
    found: list[str] = []
    for tok in re.findall(r"[A-Z][A-Z0-9]{1,6}", (text or "").upper()):
        if tok in _MCDU_SKIP or tok.isdigit():
            continue
        if re.fullmatch(r"FL\d{2,3}", tok):
            continue
        if _is_pure_airway(tok) or _is_proc_name(tok):
            continue
        if tok not in found:
            found.append(tok)
    return found


def _parse_mcdu_display(xml_text: str) -> dict:
    empty = {"fpln": False, "focus": "", "idents": [], "title": ""}
    if not xml_text or "<" not in str(xml_text):
        return empty
    try:
        root = ET.fromstring(str(xml_text))
    except ET.ParseError:
        return empty
    title = ""
    lines: list[str] = []
    for el in list(root):
        vis = _mcdu_visible(el.text or "")
        if str(el.tag).lower() == "title":
            title = vis
        elif str(el.tag).lower() == "line":
            lines.append(vis)
    title_key = re.sub(r"[^A-Z0-9]+", "", title.upper())
    fpln = "FPLN" in title_key
    idents: list[str] = []
    if fpln:
        for line in lines:
            for ident in _mcdu_idents(line):
                if ident not in idents:
                    idents.append(ident)
    return {
        "fpln": fpln,
        "focus": idents[0] if idents else "",
        "idents": idents[:12],
        "title": title.strip(),
    }


def _mcdu_fix(ident: str, near: tuple[float, float] | None) -> dict | None:
    key = ident
    if near:
        key = "%s@%.1f,%.1f" % (ident, near[0], near[1])
    if key in _mcdu_fix_cache:
        return _mcdu_fix_cache[key]
    hit = _airac_lookup(ident, near)
    if len(_mcdu_fix_cache) > 400:
        _mcdu_fix_cache.clear()
    _mcdu_fix_cache[key] = hit
    return hit


class FenixFlightPlanPoller(threading.Thread):
    """Poll Fenix GraphQL for MCDU route + EFB panel state."""

    daemon = True

    def __init__(self):
        super().__init__(name="FenixFP")
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        print("[fp] Fenix flight-plan + panel-state poller started (GraphQL :8083)", flush=True)
        last_key = None
        panel_due = 0.0
        default_due = 0.0
        route_due = 0.0
        mcdu_due = 0.0
        while not self._stop.is_set():
            now_fast = time.time()
            if now_fast >= panel_due:
                panel_due = now_fast + 0.2
                try:
                    cur = _fenix_gql_ref("control.state.string", timeout=0.35)
                    with _panel_lock:
                        if cur is not None:
                            _panel_state["panelState"] = str(cur)
                            _panel_state["ts"] = time.time()
                except Exception:
                    pass
            try:
                if time.time() < route_due:
                    refs = False
                else:
                    route_due = time.time() + 1.0
                    refs = _fenix_gql_refs(
                        ["aircraft.fms.origin", "aircraft.fms.destination", "aircraft.fms.route"],
                        timeout=0.8,
                    )
                if refs is False:
                    origin = ""
                else:
                    origin = str((refs or {}).get("aircraft.fms.origin") or "").strip().upper()
                    dest = str((refs or {}).get("aircraft.fms.destination") or "").strip().upper()
                    route = str((refs or {}).get("aircraft.fms.route") or "").strip().upper()
                    key = (origin, dest, route)
                if refs is not False and key != last_key:
                    snap = build_fenix_flightplan(origin, dest, route)
                    with _fp_lock:
                        _fp_state.update(snap)
                    last_key = key
                    print(
                        "[fp] route",
                        origin or "-",
                        dest or "-",
                        (route[:72] + "…") if len(route) > 72 else (route or "-"),
                        "legs",
                        snap.get("fpCount"),
                        flush=True,
                    )
            except Exception as e:
                with _fp_lock:
                    if not _fp_state.get("fpLegs"):
                        _fp_state["fpSource"] = f"error:{type(e).__name__}"
            now = time.time()
            if now >= mcdu_due:
                mcdu_due = now + 0.25
                try:
                    shown = _fenix_gql_refs(
                        [
                            "aircraft.mcdu1.display",
                            "aircraft.mcdu2.display",
                            "system.switches.S_CDU1_KEY_ARROW_UP",
                            "system.switches.S_CDU1_KEY_ARROW_DOWN",
                            "system.switches.S_CDU2_KEY_ARROW_UP",
                            "system.switches.S_CDU2_KEY_ARROW_DOWN",
                        ],
                        timeout=0.6,
                    )
                    page = _parse_mcdu_display(str((shown or {}).get("aircraft.mcdu1.display") or ""))
                    if not page.get("fpln"):
                        other = _parse_mcdu_display(str((shown or {}).get("aircraft.mcdu2.display") or ""))
                        if other.get("fpln"):
                            page = other

                    def _num(name: str) -> float:
                        try:
                            return float((shown or {}).get(name) or 0)
                        except (TypeError, ValueError):
                            return 0.0

                    with _mcdu_lock:
                        prev_focus = str(_mcdu_page.get("focus") or "")
                        _mcdu_page["fpln"] = bool(page.get("fpln"))
                        _mcdu_page["focus"] = str(page.get("focus") or "")
                        _mcdu_page["idents"] = list(page.get("idents") or [])
                        _mcdu_page["title"] = str(page.get("title") or "")
                        _mcdu_page["up1"] = _num("system.switches.S_CDU1_KEY_ARROW_UP")
                        _mcdu_page["dn1"] = _num("system.switches.S_CDU1_KEY_ARROW_DOWN")
                        _mcdu_page["up2"] = _num("system.switches.S_CDU2_KEY_ARROW_UP")
                        _mcdu_page["dn2"] = _num("system.switches.S_CDU2_KEY_ARROW_DOWN")
                    if page.get("fpln") and page.get("focus") and page.get("focus") != prev_focus:
                        print("[plan] MCDU", page.get("focus"), page.get("idents"), flush=True)
                except Exception:
                    pass
            if now >= default_due:
                default_due = now + 3.0
                try:
                    default = _fenix_gql_ref("control.state.default", timeout=0.4)
                    with _panel_lock:
                        if default is not None:
                            _panel_state["defaultPanelState"] = str(default)
                except Exception:
                    pass
            self._stop.wait(0.08)


def _publish_fenix_fp(data: dict) -> None:
    with _fp_lock:
        fp = dict(_fp_state)
    if not fp:
        return
    # A failed poll drops a plan only when it is not this airport.
    # A short GraphQL timeout must keep the route that was just entered.
    if str(fp.get("fpSource") or "").startswith("error:"):
        try:
            _gs = float(data.get("gs") or 0)
        except (TypeError, ValueError):
            _gs = 99.0
        _legs0 = list(fp.get("fpLegs") or [])
        _far = True
        try:
            if _legs0 and data.get("lat") is not None and data.get("lon") is not None:
                _far = haversine_nm(
                    float(data["lat"]), float(data["lon"]),
                    float(_legs0[0]["lat"]), float(_legs0[0]["lon"]),
                ) > 3.0
        except Exception:
            _far = True
        if data.get("onGround") and _gs < 5.0 and (not _legs0 or _far):
            data["fpLegs"] = []
            data["fpLegsExact"] = []
            data["fpCount"] = 0
            data["fpRoute"] = ""
            data["fpOrigin"] = ""
            data["fpDest"] = ""
            data["fpSource"] = fp.get("fpSource") or ""
            return
    src = str(fp.get("fpSource") or "")
    route_txt = str(fp.get("fpRoute") or "").strip()
    legs = list(fp.get("fpLegs") or [])
    # Fenix cleared the route. A previous flight's exact list must not stay on the ND.
    if (not legs) and (not route_txt) and (src in ("empty", "fenix-offline", "") or src.startswith("error")):
        data["fpLegs"] = []
        data["fpLegsExact"] = []
        data["fpCount"] = 0
        data["fpActiveIdx"] = 0
        data["fpActiveIdxExact"] = 0
        data["fpRoute"] = ""
        data["fpOrigin"] = ""
        data["fpDest"] = ""
        data["fpSource"] = src or "empty"
        with _fp_lock:
            _fp_state["fpLegs"] = []
            _fp_state["fpLegsExact"] = []
            _fp_state["fpCount"] = 0
            _fp_state["fpActiveIdx"] = 0
            _fp_state["fpActiveIdxExact"] = 0
        return
    active = int(fp.get("fpActiveIdx") or 0)
    # On the runway the SID loops back over the airport. Sequencing that
    # while still on the ground jumps the TO fix several legs down the route.
    hold_dep = False
    try:
        alat = float(data.get("lat"))
        alon = float(data.get("lon"))
        hold_dep = (
            bool(data.get("onGround"))
            and bool(legs)
            and haversine_nm(alat, alon, float(legs[0]["lat"]), float(legs[0]["lon"])) < 8.0
        )
        if hold_dep:
            active = 1 if len(legs) > 1 else 0
        elif legs and alat and alon:
            active = _sequence_active(legs, alat, alon, active)
    except Exception:
        pass
    # Refresh FROM/TO/LEG status from active index (additive)
    for i, leg in enumerate(legs):
        if i < active:
            leg["status"] = "FROM"
        elif i == active:
            leg["status"] = "TO"
        else:
            leg["status"] = leg.get("status") if leg.get("status") in ("TMPY", "SEC", "MISSED", "ACTIVE") else "LEG"
    data["fpLegs"] = legs
    # Fenix MCDU order is the route spine. Never reuse the expanded-list index
    # on that shorter list (that painted spine[2]=BODAN out of sequence).
    exact = [dict(lg) for lg in (fp.get("fpLegsExact") or [])] or [dict(lg) for lg in legs]
    exact_ai = 0
    alat = alon = 0.0
    try:
        alat = float(data.get("lat") or 0)
        alon = float(data.get("lon") or 0)
    except (TypeError, ValueError):
        alat, alon = 0.0, 0.0
    if hold_dep and exact:
        exact_ai = 1 if len(exact) > 1 else 0
    elif exact and alat and alon:
        exact_ai = _sequence_active(exact, alat, alon, 0)
        # Still at the origin: a DCT discBefore fix is not the active connected TO.
        if (
            exact_ai < len(exact) - 1
            and exact[exact_ai].get("discBefore")
            and haversine_nm(alat, alon, float(exact[0]["lat"]), float(exact[0]["lon"])) < 5.0
        ):
            exact_ai += 1
    # From the active TO onward, keep in-between fixes (TOD, destination).
    # Fixes before the TO stay on the spine and are not replaced by the SID.
    if legs and exact and 0 <= exact_ai < len(exact):
        to_ident = str(exact[exact_ai].get("ident") or "")
        start = next((i for i, lg in enumerate(legs) if str(lg.get("ident") or "") == to_ident), None)
        if start is not None:
            tail = []
            seen = set()
            for lg in legs[start:]:
                ident = str(lg.get("ident") or "")
                if not ident or ident in seen:
                    continue
                seen.add(ident)
                tail.append(dict(lg))
            if tail:
                exact = exact[:exact_ai] + tail
    for i, leg in enumerate(exact):
        if i < exact_ai:
            leg["status"] = "FROM"
        elif i == exact_ai:
            leg["status"] = "TO"
        else:
            stt = leg.get("status")
            leg["status"] = stt if stt in ("TMPY", "SEC", "MISSED", "ACTIVE") else "LEG"
    if exact:
        data["fpLegsExact"] = exact
    data["fpCount"] = len(legs) if legs else len(exact)
    data["fpActiveIdx"] = active
    data["fpActiveIdxExact"] = exact_ai if exact else 0
    data["fpOrigin"] = fp.get("fpOrigin") or ""
    data["fpDest"] = fp.get("fpDest") or ""
    data["fpRoute"] = fp.get("fpRoute") or ""
    data["fpSource"] = fp.get("fpSource") or ""
    # additive TMPY (never clobber live EWD buffers — GraphQL has no EWD text)
    data["fpTmpyLegs"] = list(fp.get("fpTmpyLegs") or [])
    with _panel_lock:
        ps = str(_panel_state.get("panelState") or "")
        dps = str(_panel_state.get("defaultPanelState") or "")
    data["panelState"] = ps
    data["defaultPanelState"] = dps
    data["panelIrsReady"] = _panel_state_is_irs_ready(ps)


def _h2_enc(n, bits):
    maxv = (1 << bits) - 1
    if n < maxv:
        return bytes([n])
    out = bytearray([maxv])
    n -= maxv
    while n >= 128:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _h2_lit(name, value):
    nb, vb = name.encode(), value.encode()
    return bytes([0x00]) + _h2_enc(len(nb), 7) + nb + _h2_enc(len(vb), 7) + vb


def _h2_frame(ftype, flags, stream, payload):
    return struct.pack(">I", len(payload))[1:] + bytes([ftype, flags]) + struct.pack(">I", stream) + payload


def _pb_read_varint(buf, i):
    n = 0
    sh = 0
    while i < len(buf) and sh <= 63:
        v = buf[i]
        i += 1
        n |= (v & 0x7F) << sh
        if not (v & 0x80):
            return n, i
        sh += 7
    return None, i


_FENIX_LINE_COLOR = {
    "a": "amber", "g": "green", "c": "cyan", "w": "white",
    "r": "red", "m": "magenta", "y": "yellow", "b": "blue",
}


def _pb_all(buf):
    """Every protobuf field, including repeats. _pb_fields keeps only the last."""
    out = []
    if not isinstance(buf, (bytes, bytearray)):
        return out
    i = 0
    while i < len(buf):
        key, j = _pb_read_varint(buf, i)
        if key is None:
            break
        field, wt = key >> 3, key & 7
        if field <= 0 or field > 5000:
            break
        i = j
        if wt == 0:
            val, i = _pb_read_varint(buf, i)
            if val is None:
                break
            out.append((field, val))
        elif wt == 1:
            if i + 8 > len(buf):
                break
            out.append((field, struct.unpack_from("<d", buf, i)[0]))
            i += 8
        elif wt == 5:
            if i + 4 > len(buf):
                break
            out.append((field, struct.unpack_from("<f", buf, i)[0]))
            i += 4
        elif wt == 2:
            ln, i2 = _pb_read_varint(buf, i)
            if ln is None or ln < 0 or i2 + ln > len(buf):
                break
            out.append((field, buf[i2:i2 + ln]))
            i = i2 + ln
        else:
            break
    return out


def _fenix_line_row(raw):
    """One Fenix glass line. The first letter is the color Fenix is drawing."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    nested = _pb_fields(raw).get(1)
    blob = nested if isinstance(nested, (bytes, bytearray)) else raw
    chars = []
    for ch in blob.decode("utf-8", "ignore"):
        if ch == "\n" or 32 <= ord(ch) < 127:
            chars.append(ch)
    s = "".join(chars).strip()
    if len(s) < 2:
        return None
    # Fenix packs color letters into the text: g green, c cyan before a dot
    # leader, u underline around a title. They are not part of the words.
    color = "white"
    underline = False
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        nxt = s[i + 1] if i + 1 < len(s) else ""
        prev = s[i - 1] if i else ""
        at_bound = i == 0 or prev == " "
        # Underline can sit in front of the color letter: "uaNAV ..." is amber.
        if at_bound and ch == "u" and nxt in _FENIX_LINE_COLOR:
            underline = True
            color = _FENIX_LINE_COLOR[nxt]
            i += 2
            continue
        if ch in _FENIX_LINE_COLOR and (at_bound or nxt == "."):
            color = _FENIX_LINE_COLOR[ch]
            i += 1
            if i < len(s) and s[i] == "u":
                underline = True
                i += 1
            continue
        if ch == "u" and (i + 1 >= len(s) or s[i + 1] == " ") and (i == 0 or not prev.isalnum() or prev.isupper()):
            underline = True
            i += 1
            continue
        out.append(ch)
        i += 1
    text = "".join(out).strip()
    if not text or not any(c.isalnum() or c in "+-" for c in text):
        return None
    return {"text": text, "color": color, "underline": underline}


def _fenix_ewd_from_msg(msg):
    """Upper ECAM lines Fenix itself is drawing. 173 left, 174 right, 178 TAT/SAT."""
    body = _pb_fields(msg).get(1)
    if not isinstance(body, (bytes, bytearray)):
        return None
    left, right, temps = [], [], []
    saw_left = saw_right = False
    for field, val in _pb_all(body):
        if field == 173:
            saw_left = True
            row = _fenix_line_row(val)
            if row:
                left.append(row)
        elif field == 174:
            saw_right = True
            row = _fenix_line_row(val)
            if row:
                right.append(row)
        elif field == 178:
            row = _fenix_line_row(val)
            if row:
                temps.append(row["text"])

    def _num(text):
        t = str(text).replace(" ", "").replace("+", "")
        if t in ("", "--", "---", "XX", "xx"):
            return None
        try:
            return round(float(t), 1)
        except ValueError:
            return None

    if not saw_left and not saw_right and not temps:
        return None
    return {
        "left": left[:10],
        "right": right[:10],
        "sawLeft": saw_left,
        "sawRight": saw_right,
        "tat": _num(temps[0]) if temps else None,
        "sat": _num(temps[1]) if len(temps) > 1 else None,
        "temps": bool(temps),
        "ts": time.time(),
    }


def _pb_fields(buf):
    """Field number to its last value. Nested messages stay as bytes."""
    out = {}
    i = 0
    while i < len(buf):
        key, j = _pb_read_varint(buf, i)
        if key is None:
            break
        field, wt = key >> 3, key & 7
        if field <= 0 or field > 5000:
            break
        i = j
        if wt == 0:
            val, i = _pb_read_varint(buf, i)
            if val is None:
                break
            out[field] = val
        elif wt == 1:
            if i + 8 > len(buf):
                break
            out[field] = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wt == 5:
            if i + 4 > len(buf):
                break
            out[field] = struct.unpack_from("<f", buf, i)[0]
            i += 4
        elif wt == 2:
            ln, i2 = _pb_read_varint(buf, i)
            if ln is None or ln < 0 or i2 + ln > len(buf):
                break
            out[field] = buf[i2:i2 + ln]
            i = i2 + ln
        else:
            break
    return out


def _bleed_finite(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    n = float(v)
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return n


def _js_round(n):
    """Same half-up rule the BLEED page uses via Math.round."""
    if n >= 0:
        return int(math.floor(n + 0.5))
    frac = n - math.trunc(n)
    if frac < -0.5:
        return math.trunc(n) - 1
    return math.trunc(n)


def _bleed_from_grpc(msg):
    """Indicated BLEED numbers from one Fenix aircraft-data message.

    Field 151 is the pneumatic block the ECAM page draws. Outlet and
    compressor sit on sides 5 and 6, PSI on side 2, precooler °C on side 3.
    The compressor is shown in 5 °C steps. The other three are whole numbers.
    """
    body = _pb_fields(msg).get(1)
    if not isinstance(body, (bytes, bytearray)):
        return None
    air = _pb_fields(body).get(151)
    if not isinstance(air, (bytes, bytearray)):
        return None
    node = _pb_fields(air)
    left = _pb_fields(node[5]) if isinstance(node.get(5), (bytes, bytearray)) else {}
    right = _pb_fields(node[6]) if isinstance(node.get(6), (bytes, bytearray)) else {}
    psi = _pb_fields(node[2]) if isinstance(node.get(2), (bytes, bytearray)) else {}
    hot = _pb_fields(node[3]) if isinstance(node.get(3), (bytes, bytearray)) else {}

    def whole(v):
        n = _bleed_finite(v)
        return None if n is None else _js_round(n)

    def step5(v):
        n = _bleed_finite(v)
        return None if n is None else int(math.floor(n / 5.0 + 0.5)) * 5

    got = {
        "packTemp1": whole(left.get(4)),
        "packTemp2": whole(right.get(4)),
        "compTemp1": step5(left.get(3)),
        "compTemp2": step5(right.get(3)),
        "bleedPsi1": whole(psi.get(1)),
        "bleedPsi2": whole(psi.get(2)),
        "precooler1": whole(hot.get(1)),
        "precooler2": whole(hot.get(2)),
    }
    cab = _pb_fields(node[10]) if isinstance(node.get(10), (bytes, bytearray)) else {}

    def tenth(v):
        n = _bleed_finite(v)
        return None if n is None else _js_round(n * 10.0) / 10.0

    def step50(v):
        n = _bleed_finite(v)
        return None if n is None else int(math.floor(n / 50.0 + 0.5)) * 50

    ofv = _bleed_finite(cab.get(6))
    sys_n = cab.get(9)

    def vent(raw, open_v, closed_v):
        # Missing means the valve is open. 2 is the closed stop seen with thrust.
        if not isinstance(raw, int):
            return open_v
        if raw >= 2:
            return closed_v
        if raw == 1:
            return 1
        return open_v

    got.update({
        "deltaP": tenth(cab.get(1)),
        "cabVs": step50(cab.get(2)),
        "cabAlt": step50(cab.get(3)),
        "ldgElev": step50(cab.get(7)),
        "ofv": None if ofv is None else max(0, min(100, _js_round(ofv * 100.0))),
        "pressSys": int(sys_n) if isinstance(sys_n, int) and sys_n in (1, 2) else None,
        "inletValve": vent(cab.get(4), 0, 2),
        "outletValve": vent(cab.get(5), 2, 0),
    })
    # Fields 18–26 are the ELEC page: GEN, TR, battery. Whole numbers, like the glass.
    top = _pb_fields(body)

    def blk(n):
        raw = top.get(n)
        return _pb_fields(raw) if isinstance(raw, (bytes, bytearray)) else None

    def put_gen(block, side):
        if not block:
            return
        got[f"gen{side}Pct"] = whole(block.get(1))
        got[f"gen{side}V"] = whole(block.get(2))
        got[f"gen{side}Hz"] = whole(block.get(3))
        got[f"idg{side}C"] = whole(block.get(5))
        if block.get(4) in (0, 1):
            got[f"gen{side}Indic"] = int(block.get(4))

    def put_tr(block, side):
        if not block:
            return
        got[f"tr{side}V"] = whole(block.get(1))
        got[f"tr{side}A"] = whole(block.get(2))

    def put_bat(block, side):
        if not block:
            return
        got[f"bat{side}V"] = whole(block.get(1))
        # A missing amp field is the protobuf zero, which the glass draws as 0 A.
        got[f"bat{side}A"] = 0 if block.get(2) is None else whole(block.get(2))

    put_gen(blk(18), 1)
    put_gen(blk(19), 2)
    put_tr(blk(20), 1)
    put_tr(blk(21), 2)
    put_bat(blk(25), 1)
    put_bat(blk(26), 2)
    # Field 23 is the external-power box on the ELEC page: volts, then hertz.
    ext = blk(23)
    if ext:
        got["extBusV"] = whole(ext.get(1))
        got["extBusHz"] = whole(ext.get(2))
    # Field 133 is the HYD page. 1/2/3 are GREEN, BLUE, YELLOW.
    # Pressure is the indicated PSI, quantity is the reservoir in litres.
    hyd = blk(133)
    if hyd:
        for idx, tag in ((1, "G"), (2, "B"), (3, "Y")):
            raw = hyd.get(idx)
            block = _pb_fields(raw) if isinstance(raw, (bytes, bytearray)) else None
            if not block:
                continue
            psi = step50(block.get(1))
            if psi is not None and psi < 100:
                psi = 0
            got[f"hyd{tag}Psi"] = psi
            got[f"hyd{tag}Qty"] = tenth(block.get(2))
            if block.get(4) in (0, 1):
                got[f"hyd{tag}On"] = int(block.get(4))
    # Field 151.7 is the COND page. Cabins 1..3, ducts 4..6, trim valves 7..9.
    # Aft compartment is 11 and 14. Pack outlet temps are not cabin temps.
    raw151 = top.get(151)
    if isinstance(raw151, (bytes, bytearray)):
        raw7 = _pb_fields(raw151).get(7)
        if isinstance(raw7, (bytes, bytearray)):
            cond = _pb_fields(raw7)
            for idx, key in (
                (1, "condCab1"), (2, "condCab2"), (3, "condCab3"),
                (4, "condDuct1"), (5, "condDuct2"), (6, "condDuct3"),
                (11, "condAftCab"), (12, "condAftDuct"),
            ):
                got[key] = whole(cond.get(idx))
            for idx, key in ((7, "condVlv1"), (8, "condVlv2"), (9, "condVlv3")):
                n = _bleed_finite(cond.get(idx))
                if n is not None:
                    got[key] = round(max(0.0, min(1.0, n)), 3)
    oxy = blk(180)
    if oxy:
        got["oxyPsi"] = whole(oxy.get(5))
    # Field 138 is the four main-wheel brake temperatures. Field 139 is the
    # indicated tire pressure: nose left/right, then wheels 1 to 4.
    temps = blk(138)
    if temps:
        for idx, key in ((1, "wheelT1"), (2, "wheelT2"), (3, "wheelT3"), (4, "wheelT4")):
            got[key] = whole(temps.get(idx))
    press = blk(139)
    if press:
        for idx, key in (
            (1, "wheelPnL"), (2, "wheelPnR"),
            (3, "wheelP1"), (4, "wheelP2"), (5, "wheelP3"), (6, "wheelP4"),
        ):
            got[key] = whole(press.get(idx))
    # Field 134 is the FUEL page. Tank fields 1..5 are outer, inner, centre.
    # A missing tank is the indicated zero. Used fuel is per engine, not the sum field.
    fuel = blk(134)
    if fuel:
        def step10(v):
            n = _bleed_finite(v)
            if n is None:
                return 0
            return int(math.floor(n / 10.0 + 0.5)) * 10

        tanks = _pb_fields(fuel.get(12)) if isinstance(fuel.get(12), (bytes, bytearray)) else None
        if tanks is not None:
            for idx, key in ((1, "fuelLo"), (2, "fuelLi"), (3, "fuelC"), (4, "fuelRi"), (5, "fuelRo")):
                got[key] = 0 if tanks.get(idx) is None else step10(tanks.get(idx))
        used = _pb_fields(fuel.get(13)) if isinstance(fuel.get(13), (bytes, bytearray)) else None
        if used:
            got["fuelUsedInd1"] = whole(used.get(1))
            got["fuelUsedInd2"] = whole(used.get(2))
        temps = _pb_fields(fuel.get(14)) if isinstance(fuel.get(14), (bytes, bytearray)) else None
        if temps:
            got["fuelTempL"] = whole(temps.get(2))
            got["fuelTempR"] = whole(temps.get(3))

        def pump_mode(n):
            # 0 off, 1 low pressure, 2 running. Field 2 is the LO indication.
            raw = fuel.get(n)
            block = _pb_fields(raw) if isinstance(raw, (bytes, bytearray)) else None
            if not block:
                return 0
            on = block.get(1) == 1
            lo = block.get(2) == 1
            if on and lo:
                return 1
            if on:
                return 2
            return 0

        got["fuelPumpL1"] = pump_mode(2)
        got["fuelPumpL2"] = pump_mode(3)
        got["fuelPumpC1"] = pump_mode(4)
        got["fuelPumpC2"] = pump_mode(5)
        got["fuelPumpR1"] = pump_mode(6)
        got["fuelPumpR2"] = pump_mode(7)
        if tanks is not None:
            fob_ind = _bleed_finite(tanks.get(6))
            if fob_ind is not None:
                got["fuelFobInd"] = int(math.floor(fob_ind / 10.0 + 0.5)) * 10
        xfer = _pb_fields(fuel.get(11)) if isinstance(fuel.get(11), (bytes, bytearray)) else None
        if xfer:
            if xfer.get(3) in (0, 1):
                got["fuelXferL"] = int(xfer.get(3))
            if xfer.get(4) in (0, 1):
                got["fuelXferR"] = int(xfer.get(4))

    cleaned = {k: v for k, v in got.items() if v is not None}
    return cleaned or None


def _fenix_read_ref(name):
    """One read-only Fenix dataref. None when the ref is missing."""
    try:
        pb = bytes([0x0A, len(name)]) + name.encode()
        body = b"\x00" + len(pb).to_bytes(4, "big") + pb
        sock = socket.create_connection(("127.0.0.1", 18083), 1.5)
        sock.settimeout(1.5)
    except Exception:
        return None
    try:
        headers = b"".join([
            _h2_lit(":method", "POST"),
            _h2_lit(":scheme", "http"),
            _h2_lit(":path", "/ProsimRemoting.GrpcSdk/ReadDataRef"),
            _h2_lit(":authority", "127.0.0.1:18083"),
            _h2_lit("content-type", "application/grpc"),
            _h2_lit("te", "trailers"),
        ])
        sock.sendall(
            b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
            + _h2_frame(4, 0, 0, struct.pack(">HI", 4, 16_000_000))
            + _h2_frame(8, 0, 0, struct.pack(">I", 16_000_000))
            + _h2_frame(1, 4, 1, headers)
            + _h2_frame(8, 0, 1, struct.pack(">I", 16_000_000))
            + _h2_frame(0, 1, 1, body)
        )
        buf = grpc = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return None
            buf += chunk
            while len(buf) >= 9:
                ln = int.from_bytes(buf[0:3], "big")
                if ln > 2_000_000 or len(buf) < 9 + ln:
                    break
                ftype, flags, payload = buf[3], buf[4], buf[9:9 + ln]
                buf = buf[9 + ln:]
                if ftype == 4 and not (flags & 1):
                    sock.sendall(_h2_frame(4, 1, 0, b""))
                elif ftype == 6:
                    sock.sendall(_h2_frame(6, 1, 0, payload))
                elif ftype == 0 and payload:
                    grpc += payload
                    if len(grpc) >= 5:
                        mlen = int.from_bytes(grpc[1:5], "big")
                        if 0 <= mlen <= 100_000 and len(grpc) >= 5 + mlen:
                            fields = _pb_fields(grpc[5:5 + mlen])
                            raw = fields.get(2)
                            if isinstance(raw, (bytes, bytearray)):
                                for val in _pb_fields(raw).values():
                                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                                        return val
                            return None
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return None


def _ensure_simconnect_dll() -> None:
    """The frozen program loads SimConnect.dll from beside SimConnect.py in its extract folder."""
    try:
        import os
        import shutil
        from pathlib import Path
        import SimConnect as sc
        dest = Path(sc.__file__).resolve().parent / "SimConnect.dll"
        if dest.is_file() and dest.stat().st_size > 1000:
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
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    except Exception:
        pass


class SimConnectStreamer(threading.Thread):
    """Background SimConnect reader @ ~40 Hz with auto-reconnect."""

    daemon = True

    def __init__(self):
        super().__init__(name="SimConnectStreamer")
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self._loop()
            except Exception as e:
                with _live_lock:
                    _live_state["connected"] = False
                    _live_state["error"] = str(e)[:120]
                    _live_state["data"] = {}
                self._broadcast()
                time.sleep(2.0)

    def _loop(self):
        _ensure_simconnect_dll()
        try:
            from SimConnect import SimConnect, AircraftRequests
        except Exception as e:
            with _live_lock:
                _live_state["connected"] = False
                _live_state["error"] = f"SimConnect import: {e}"
            time.sleep(3.0)
            return

        sm = None
        sm_att = None
        att_stop = threading.Event()
        try:
            sm = SimConnect()
            sm.handle_state_event = lambda pData: _note_msfs_pln_path(getattr(pData, "szString", b""))
            # Main AQ: long TTL — hot loop must NEVER block on .value
            aq = AircraftRequests(sm, _time=10_000)
            lvars = self._make_lvars(sm)
            # Own datum per engine. AircraftRequests shares one :index and returns 0.
            from SimConnect.RequestList import Request
            self._fuel_used_req = tuple(
                Request(
                    [f"GENERAL ENG FUEL USED SINCE START:{i}".encode(), b"Kilograms"],
                    sm, _time=1000, _dec=f"fenix-fused-{i}", _attemps=1,
                )
                for i in ("1", "2")
            )
        except Exception as e:
            with _live_lock:
                _live_state["connected"] = False
                _live_state["error"] = f"waiting MSFS ({e})"
            time.sleep(2.5)
            return

        with _live_lock:
            _live_state["connected"] = True
            _live_state["error"] = ""
        print("[live] SimConnect connected (+ Fenix LVars, fast/slow pipeline)")
        # A reloaded flight must not keep the previous IRS alignment.
        self._fenix_align_hold = False
        self._fenix_align_n = 0
        self._att_sticky = False
        self._hdg_sticky = False
        self._irs_panel = None
        self._irs_cold_latch = False

        frames = 0
        t0 = time.time()
        self._lv_cache = {}
        self._aq_cache = {}
        self._aq_lock = threading.Lock()
        self._aq_rot = 0
        self._sm = sm
        self._settable: dict[str, Any] = {}
        self._ae = None
        try:
            from SimConnect import AircraftEvents
            self._ae = AircraftEvents(sm)
        except Exception:
            self._ae = None
        cached = {}
        lv_names = list(lvars.keys())
        lv_rot = 0
        SYS_DT = 0.08   # fat mid partial (~12 Hz) — keeps pywebview free for PFD SVG
        DEEP_DT = 2.0
        MICRO_DT = 0.016  # ~60 Hz micro — matches display rAF, less JSON parse load
        last_sys_t = 0.0
        last_deep_t = 0.0
        last_mid_t = 0.0
        # Additive: dedicated HOT SimVar set (~every 2–4 ms) so PFD/ND never starve
        # while the long mid-cycle still feeds engines/ECAM/COM (unchanged sources).
        att_hot = (
            "PLANE_PITCH_DEGREES", "PLANE_BANK_DEGREES",
            "AIRSPEED_INDICATED", "INDICATED_ALTITUDE", "VERTICAL_SPEED",
            "PLANE_HEADING_DEGREES_MAGNETIC",
            "PLANE_PITCH_DEGREES", "PLANE_BANK_DEGREES",
            "PLANE_LATITUDE", "PLANE_LONGITUDE",
            "GPS_GROUND_MAGNETIC_TRACK", "GROUND_VELOCITY",
            # additive: ND GS/TAS/wind must ride the hot AQ cadence (was mid-only → sticky)
            "AIRSPEED_TRUE", "AMBIENT_WIND_DIRECTION", "AMBIENT_WIND_VELOCITY",
            "PLANE_PITCH_DEGREES", "PLANE_BANK_DEGREES",
            "AIRSPEED_INDICATED", "INDICATED_ALTITUDE",
            "TURN_COORDINATOR_BALL", "ACCELERATION_BODY_Z",
            "SIM_ON_GROUND", "VERTICAL_SPEED",
            "PLANE_HEADING_DEGREES_MAGNETIC", "GROUND_VELOCITY",
            "RADIO_HEIGHT", "PLANE_ALT_ABOVE_GROUND",
        )
        # Mid/slow AQ — engines, baro, ECAM geometry, radios (kept fully additive)
        att_cycle = (
            "TURB_ENG_N1:1", "TURB_ENG_N1:2",
            "KOHLSMAN_SETTING_MB", "KOHLSMAN_SETTING_MB:1", "KOHLSMAN_SETTING_MB:2",
            "TURB_ENG_N2:1", "TURB_ENG_N2:2",
            "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:1", "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:2",
            "ENG_FUEL_FLOW_GPH:1", "ENG_FUEL_FLOW_GPH:2",
            "FLAPS_HANDLE_INDEX",
            "BRAKE_PARKING_POSITION", "BRAKE_PARKING_INDICATOR",
            "CABIN_SEATBELTS_ALERT_SWITCH", "CABIN_NO_SMOKING_ALERT_SWITCH",
            "SPOILERS_ARMED",
            "GENERAL_ENG_THROTTLE_LEVER_POSITION:1", "GENERAL_ENG_THROTTLE_LEVER_POSITION:2",
            # additive ENGINE page: oil / fuel used / vib + SAT/TAT/GW
            "ENG_OIL_QUANTITY:1", "ENG_OIL_QUANTITY:2",
            "ENG_OIL_PRESSURE:1", "ENG_OIL_PRESSURE:2",
            "ENG_OIL_TEMPERATURE:1", "ENG_OIL_TEMPERATURE:2",
            "GENERAL_ENG_FUEL_USED_SINCE_START:1", "GENERAL_ENG_FUEL_USED_SINCE_START:2",
            "TURB_ENG_VIBRATION:1", "TURB_ENG_VIBRATION:2",
            "TOTAL_WEIGHT", "AMBIENT_TEMPERATURE", "TOTAL_AIR_TEMPERATURE", "ZULU_TIME",
            # additive Lower ECAM SD: press / flight controls / gear / fuel temp
            "PRESSURIZATION_CABIN_ALTITUDE", "PRESSURIZATION_PRESSURE_DIFFERENTIAL",
            "PRESSURIZATION_CABIN_ALTITUDE_RATE",
            "AILERON_POSITION", "ELEVATOR_POSITION", "RUDDER_POSITION",
            "GEAR_LEFT_POSITION", "GEAR_CENTER_POSITION", "GEAR_RIGHT_POSITION",
            "FUEL_TANK_LEFT_MAIN_TEMPERATURE", "FUEL_TANK_RIGHT_MAIN_TEMPERATURE",
            # additive live FOB (was deep-only / wrong unit → Upper ECAM desync)
            "FUEL_TOTAL_QUANTITY", "FUEL_TOTAL_QUANTITY_WEIGHT",
            "COM_ACTIVE_FREQUENCY:1", "COM_STANDBY_FREQUENCY:1",
            "COM_ACTIVE_FREQUENCY:2", "COM_STANDBY_FREQUENCY:2",
            "COM_ACTIVE_FREQUENCY:3", "COM_STANDBY_FREQUENCY:3",
            # additive EPR + ILS deviation
            "TURB_ENG_PRESSURE_RATIO:1", "TURB_ENG_PRESSURE_RATIO:2",
            "NAV_CDI:1", "NAV_GSI:1", "NAV_HAS_LOCALIZER:1", "NAV_HAS_GLIDE_SLOPE:1",
            # additive PFD slip + marker beacons
            "INCIDENCE_BETA",
            "OUTER_MARKER", "MIDDLE_MARKER", "INNER_MARKER",
            # additive EXT PWR (MSFS GPU) — Fenix U-light often lags
            "EXTERNAL_POWER_ON", "EXTERNAL_POWER_AVAILABLE",
            # keep lat/lon/gs also in mid as backup (hot already owns them)
            "PLANE_LATITUDE", "PLANE_LONGITUDE", "GROUND_VELOCITY",
            "AIRSPEED_TRUE", "AIRSPEED_MACH", "RADIO_HEIGHT",
            "DECISION_HEIGHT",
            "AMBIENT_WIND_DIRECTION", "AMBIENT_WIND_VELOCITY",
            "PLANE_ALTITUDE",
            # ND magvar + VOR/ADF needles
            "MAGVAR",
            "NAV_RELATIVE_BEARING_TO_STATION:1", "NAV_RELATIVE_BEARING_TO_STATION:2",
            "NAV_ACTIVE_FREQUENCY:1", "NAV_ACTIVE_FREQUENCY:2",
            "NAV_DME:1", "NAV_DME:2", "NAV_OBS:1", "NAV_OBS:2",
            "NAV_HAS_NAV:1", "NAV_HAS_NAV:2",
            "ADF_RADIAL:1", "ADF_RADIAL:2",
            "ADF_ACTIVE_FREQUENCY:1", "ADF_ACTIVE_FREQUENCY:2",
        )

        def _efis_ultra_worker():
            """Dedicated SC: only ND mode/zoom/LS/baro — keep EFIS snappy."""
            sm3 = None
            sm4 = None
            try:
                from SimConnect.RequestList import Request
                fcu_defs = (
                    ("L:N_FCU_HEADING", b"L:N_FCU_HEADING", b"Number"),
                    ("L:I_FCU_HEADING_MANAGED", b"L:I_FCU_HEADING_MANAGED", b"Number"),
                    ("L:B_FCU_HEADING_DASHED", b"L:B_FCU_HEADING_DASHED", b"Number"),
                    ("L:N_FCU_SPEED", b"L:N_FCU_SPEED", b"Number"),
                    ("L:I_FCU_SPEED_MANAGED", b"L:I_FCU_SPEED_MANAGED", b"Number"),
                    ("L:N_FCU_ALTITUDE", b"L:N_FCU_ALTITUDE", b"Number"),
                    ("L:I_FCU_ALT_MANAGED", b"L:I_FCU_ALT_MANAGED", b"Number"),
                    ("L:N_FCU_VERTICAL_SPEED", b"L:N_FCU_VERTICAL_SPEED", b"Number"),
                    ("L:N_FCU_VS", b"L:N_FCU_VS", b"Number"),
                    ("L:S_FCU_VERTICAL_SPEED", b"L:S_FCU_VERTICAL_SPEED", b"Number"),
                    ("L:S_FCU_EFIS1_ND_MODE", b"L:S_FCU_EFIS1_ND_MODE", b"Number"),
                    ("L:S_FCU_EFIS1_ND_ZOOM", b"L:S_FCU_EFIS1_ND_ZOOM", b"Number"),
                    ("L:N_FCU_EFIS1_BARO_HPA", b"L:N_FCU_EFIS1_BARO_HPA", b"Number"),
                    ("L:N_FCU_EFIS1_BARO_STD", b"L:N_FCU_EFIS1_BARO_STD", b"Number"),
                    ("L:S_FCU_EFIS1_BARO_STD", b"L:S_FCU_EFIS1_BARO_STD", b"Number"),
                    ("L:S_FCU_EFIS1_BARO_MODE", b"L:S_FCU_EFIS1_BARO_MODE", b"Number"),
                    ("L:I_FCU_AP1", b"L:I_FCU_AP1", b"Number"),
                    ("L:I_FCU_EFIS1_FD", b"L:I_FCU_EFIS1_FD", b"Number"),
                )

                def _on_fcu(vals, _defs=fcu_defs):
                    upd = {}
                    for i, (key, _d, _u) in enumerate(_defs):
                        if i < len(vals):
                            upd[key] = vals[i]
                    if upd:
                        self._lv_cache.update(upd)

                sm3 = _open_sim_stream(fcu_defs, _on_fcu)
                print("[live] FCU heading stream on (sim frame)", flush=True)
                # ISIS baro/LS/bugs + Fenix/FWC EWD line codes — own stream so a
                # rejected name cannot shift the FCU heading/altitude/speed values.
                extra_ok = []
                extra_defs = []
                for _nm in (
                    "L:N_MIP_ISFD_BARO_HPA", "L:N_MIP_ISFD_BARO", "L:E_MIP_ISFD_BARO",
                    "L:B_MIP_ISFD_BARO_STD", "L:S_MIP_ISFD_BARO_BUTTON",
                    "L:B_MIP_ISFD_LS", "L:S_MIP_ISFD_LS",
                    "L:B_MIP_ISFD_BUGS", "L:S_MIP_ISFD_BUGS",
                    "L:S_MIP_ISFD_PLUS", "L:S_MIP_ISFD_MINUS", "L:S_MIP_ISFD_RST",
                    "L:N_DISPLAY_BRIGHTNESS_STANDBY",
                    "L:N_MIP_ISFD_BUG1", "L:N_MIP_ISFD_BUG2",
                    "L:N_MIP_ISFD_BUG3", "L:N_MIP_ISFD_BUG4",
                    # 12 ECAM system keys + the real CLR keys. A press is one sim frame.
                    "L:S_ECAM_ENGINE", "L:S_ECAM_BLEED", "L:S_ECAM_CAB_PRESS",
                    "L:S_ECAM_ELEC", "L:S_ECAM_HYD", "L:S_ECAM_FUEL",
                    "L:S_ECAM_APU", "L:S_ECAM_COND", "L:S_ECAM_DOOR",
                    "L:S_ECAM_WHEEL", "L:S_ECAM_FCTL", "L:S_ECAM_STATUS",
                    "L:S_ECAM_ALL", "L:S_ECAM_CLR", "L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT",
                    "L:S_ECAM_RCL", "L:S_ECAM_TO",
                    "L:S_DISPLAY_ATT_HDG", "L:S_DISPLAY_AIR_DATA",
                    "L:S_DISPLAY_EIS_DMC", "L:S_DISPLAY_ECAM_ND_XFR",
                    "L:S_FCU_EFIS2_ND_MODE", "L:S_FCU_EFIS2_ND_ZOOM",
                    "L:S_FCU_EFIS2_BARO_MODE", "L:S_FCU_EFIS2_NAV1", "L:S_FCU_EFIS2_NAV2",
                    "L:N_FCU_EFIS2_BARO_HPA", "L:N_FCU_EFIS2_BARO_INHG",
                    "L:S_FCU_EFIS2_BARO_STD", "L:N_FCU_EFIS2_BARO_STD",
                    "L:I_FCU_EFIS1_LS", "L:S_FCU_EFIS1_LS",
                    "L:I_FCU_EFIS2_FD", "L:I_FCU_EFIS2_LS",
                    "L:I_FCU_EFIS2_CSTR", "L:I_FCU_EFIS2_WPT", "L:I_FCU_EFIS2_VORD",
                    "L:I_FCU_EFIS2_NDB", "L:I_FCU_EFIS2_ARPT",
                    "L:B_FC_SPEEDBRAKE", "L:A_FC_SPEEDBRAKE",
                    "L:A_FC_BRAKE_PEDAL_LEFT", "L:A_FC_BRAKE_PEDAL_RIGHT",
                    "L:N_FC_SIDESTICK_CAPT_PITCH", "L:N_FC_SIDESTICK_CAPT_BANK",
                    "L:N_FC_SIDESTICK_FO_PITCH", "L:N_FC_SIDESTICK_FO_BANK",
                    "L:N_FC_RUDDER", "L:N_FC_RUDDER_PEDAL",
                    "L:N_FC_PEDAL_RUDDER_CAPT", "L:N_FC_PEDAL_RUDDER_FO",
                    "L:A_FC_ELEVATOR_TRIM",
                    "L:S_OH_FLT_CTL_ELAC_1", "L:S_OH_FLT_CTL_ELAC_2",
                    "L:S_OH_FLT_CTL_SEC_1", "L:S_OH_FLT_CTL_SEC_2", "L:S_OH_FLT_CTL_SEC_3",
                    "L:I_OH_FLT_CTL_ELAC_1_U", "L:I_OH_FLT_CTL_ELAC_2_U",
                    "L:I_OH_FLT_CTL_SEC_1_U", "L:I_OH_FLT_CTL_SEC_2_U", "L:I_OH_FLT_CTL_SEC_3_U",
                    "L:S_MIP_PARKING_BRAKE",
                    "L:S_FC_FLAPS",
                    "L:S_MIP_AUTOBRAKE_LO", "L:S_MIP_AUTOBRAKE_MED", "L:S_MIP_AUTOBRAKE_MAX",
                    "L:I_MIP_AUTOBRAKE_MAX_U", "L:I_MIP_AUTOBRAKE_MED_U", "L:I_MIP_AUTOBRAKE_LO_U",
                    "L:I_MIP_AUTOBRAKE_MAX_L", "L:I_MIP_AUTOBRAKE_MED_L", "L:I_MIP_AUTOBRAKE_LO_L",
                    "L:I_ECAM_ENGINE", "L:I_ECAM_BLEED", "L:I_ECAM_CAB_PRESS",
                    "L:I_ECAM_ELEC", "L:I_ECAM_HYD", "L:I_ECAM_FUEL",
                    "L:I_ECAM_APU", "L:I_ECAM_COND", "L:I_ECAM_DOOR",
                    "L:I_ECAM_WHEEL", "L:I_ECAM_FCTL", "L:I_ECAM_STATUS", "L:I_ECAM_ALL",
                    "L:I_MIP_ATC_MSG_CAPT_U", "L:I_MIP_ATC_MSG_CAPT_L",
                    "L:I_MIP_ATC_MSG_FO_U", "L:I_MIP_ATC_MSG_FO_L",
                    "L:A_DISPLAY_BRIGHTNESS_CO", "L:A_DISPLAY_BRIGHTNESS_FO",
                    "L:A_DISPLAY_BRIGHTNESS_CI", "L:A_DISPLAY_BRIGHTNESS_CI_OUTER",
                    "L:A_DISPLAY_BRIGHTNESS_FI", "L:A_DISPLAY_BRIGHTNESS_FI_OUTER",
                    "L:A_DISPLAY_BRIGHTNESS_ECAM_U", "L:A_DISPLAY_BRIGHTNESS_ECAM_L",
                    "L:I_FCU_ATHR", "L:I_FCU_EXPED",
                ):
                    extra_defs.append((_nm, _nm.encode("ascii"), b"Number"))
                for _side in ("LEFT", "RIGHT"):
                    for _i in range(1, 8):
                        for _nm in (
                            f"L:A32NX_Ewd_LOWER_{_side}_LINE_{_i}",
                            f"L:A32NX_EWD_LOWER_{_side}_LINE_{_i}",
                        ):
                            extra_defs.append((_nm, _nm.encode("ascii"), b"Number"))
                for _side in ("LEFT", "RIGHT"):
                    for _i in range(1, 19):
                        _nm = f"L:A32NX_STATUS_{_side}_LINE_{_i}"
                        extra_defs.append((_nm, _nm.encode("ascii"), b"Number"))

                def _on_extra(vals):
                    upd = {}
                    for i, (key, _d, _u) in enumerate(extra_ok):
                        if i < len(vals):
                            upd[key] = vals[i]
                    if not upd:
                        return
                    # CLR / T.O / RCL are one sim frame. Latch the rise here, fill may run later.
                    pulses = getattr(self, "_btn_pulses", None)
                    prevs = getattr(self, "_btn_stream_prev", None)
                    if not isinstance(pulses, dict):
                        pulses = {}
                        self._btn_pulses = pulses
                    if not isinstance(prevs, dict):
                        prevs = {}
                        self._btn_stream_prev = prevs
                    for key in (
                        "L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT", "L:S_ECAM_CLR",
                        "L:S_ECAM_TO", "L:S_ECAM_RCL",
                        "L:S_ECAM_ENGINE", "L:S_ECAM_BLEED", "L:S_ECAM_CAB_PRESS",
                        "L:S_ECAM_ELEC", "L:S_ECAM_HYD", "L:S_ECAM_FUEL",
                        "L:S_ECAM_APU", "L:S_ECAM_COND", "L:S_ECAM_DOOR",
                        "L:S_ECAM_WHEEL", "L:S_ECAM_FCTL", "L:S_ECAM_STATUS",
                        "L:S_ECAM_ALL",
                    ):
                        if key not in upd or upd[key] is None:
                            continue
                        try:
                            cur = float(upd[key])
                        except (TypeError, ValueError):
                            continue
                        prev = prevs.get(key)
                        prevs[key] = cur
                        # Page keys only count upward. A power-up reset back to 0 is not a press.
                        rose = prev is not None and cur > float(prev) + 0.25
                        if key in ("L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT", "L:S_ECAM_CLR", "L:S_ECAM_TO", "L:S_ECAM_RCL"):
                            rose = prev is not None and abs(cur - float(prev)) > 0.25
                        if rose:
                            pulses[key] = True
                            if key == "L:S_ECAM_TO":
                                self._to_memo_hold = True
                    self._lv_cache.update(upd)

                sm4 = _open_sim_stream(extra_defs, _on_extra, accepted=extra_ok)
                print("[live] ISIS + EWD line stream on (%d datums)" % len(extra_ok), flush=True)
                _ewd_tables()
                # BARO/STD first — user-visible lag was worst here
                ultra_hot = (
                    "L:N_FC_SIDESTICK_CAPT_PITCH", "L:N_FC_SIDESTICK_CAPT_BANK",
                    "L:N_FC_SIDESTICK_FO_PITCH", "L:N_FC_SIDESTICK_FO_BANK",
                    "L:N_FC_RUDDER", "L:N_FC_RUDDER_PEDAL",
                    "L:N_FC_PEDAL_RUDDER_CAPT", "L:N_FC_PEDAL_RUDDER_FO",
                    "L:A_ENG_REVERSER_1", "L:A_ENG_REVERSER_2",
                    "L:N_ENG_REVERSER_1", "L:N_ENG_REVERSER_2",
                    "L:S_ENG_REVERSER_1", "L:S_ENG_REVERSER_2",
                    "L:A_REV_1", "L:A_REV_2", "L:B_ENG_REV_1", "L:B_ENG_REV_2",
                    "L:S_FCU_EFIS1_BARO_STD", "L:S_FCU_EFIS1_BARO_MODE",
                    "L:N_FCU_EFIS1_BARO_STD", "L:N_FCU_EFIS1_BARO_HPA",
                    "L:N_FCU_EFIS1_BARO_INHG", "L:N_FCU_EFIS1_BARO",
                    "L:S_FCU_EFIS1_ND_MODE", "L:S_FCU_EFIS1_ND_ZOOM",
                    "L:N_FCU_EFIS1_ND_ZOOM", "L:S_FCU_EFIS1_LS", "L:I_FCU_EFIS1_LS",
                    # Filter lamps must be ultra-hot (were memo → ~300ms lag vs mode/zoom)
                    "L:I_FCU_EFIS1_CSTR", "L:I_FCU_EFIS1_WPT", "L:I_FCU_EFIS1_VORD",
                    "L:I_FCU_EFIS1_NDB", "L:I_FCU_EFIS1_ARPT", "L:I_FCU_EFIS1_WXR",
                    "L:A_FCU_EFIS1_CSTR", "L:A_FCU_EFIS1_WPT", "L:A_FCU_EFIS1_VORD",
                    "L:A_FCU_EFIS1_NDB", "L:A_FCU_EFIS1_ARPT", "L:A_FCU_EFIS1_WXR",
                    "L:S_FCU_EFIS1_WXR", "L:I_ND_WXR",
                    "L:S_WR_SYS", "L:S_WR_MODE", "L:S_WR_AUTO", "L:B_WR_AUTO", "L:N_WR_TILT",
                    "L:S_FCU_EFIS1_TERR", "L:I_FCU_EFIS1_TERR", "L:S_FCU_EFIS1_TERRONND",
                    "L:A_FCU_EFIS1_TERR", "L:B_ND_TERR", "L:I_ND_TERR", "L:S_ND_TERR",
                    # Fenix/FBW TERR ON ND pushbutton
                    "L:A32NX_EFIS_TERR_L_ACTIVE", "L:A32NX_EFIS_TERR_R_ACTIVE",
                    "L:BTN_TERRONND_L_ACTIVE", "L:A32NX_EFIS_TERR_1_ACTIVE",
                    "L:S_MIP_GPWS_TERRAIN_ON_ND_CAPT", "L:I_MIP_GPWS_TERRAIN_ON_ND_CAPT",
                    "L:B_MIP_GPWS_TERRAIN_ON_ND_CAPT",
                    # additive: FCU HDG knob must be ultra-hot (was mid-only → stuck cyan bug)
                    "L:N_FCU_HEADING", "L:I_FCU_HEADING_MANAGED", "L:B_FCU_HEADING_DASHED",
                    "L:S_FCU_HEADING_PUSH", "L:S_FCU_HEADING_PULL",
                    "L:I_FCU_AP1", "L:I_FCU_AP2", "L:I_FCU_EFIS1_FD",
                    "L:N_FCU_SPEED", "L:N_FCU_ALTITUDE", "L:N_FCU_VERTICAL_SPEED",
                    "L:N_FCU_VS", "L:S_FCU_VERTICAL_SPEED",
                    # additive: IRS/ATT must poll fast — main LVar rotation was stuck at 0
                    "L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE",
                    "L:I_OH_NAV_IR1_ALIGN", "L:I_OH_NAV_IR2_ALIGN", "L:I_OH_NAV_IR3_ALIGN",
                    "L:B_ADIRS_IR1_ALIGNED", "L:B_ADIRS_IR2_ALIGNED", "L:B_ADIRS_IR3_ALIGNED",
                    "L:B_ADIRS_ALIGNED", "L:B_EIS_ATT_VALID", "L:B_EIS_HDG_VALID",
                    # BAT 1/2 must not wait on the mid rotation — ELEC was lagging the switch.
                    "L:S_OH_ELEC_BAT1", "L:S_OH_ELEC_BAT2",
                    "L:N_ELEC_VOLT_BAT_1", "L:N_ELEC_VOLT_BAT_2",
                    "L:N_ELEC_AMP_BAT_1", "L:N_ELEC_AMP_BAT_2",
                    # additive ISIS/ISFD hot — Fenix Cockpit_Behavior.xml names (poll first)
                    "L:N_DISPLAY_BRIGHTNESS_STANDBY", "L:N_MIP_ISFD_BARO_HPA", "L:E_MIP_ISFD_BARO",
                    "L:B_MIP_ISFD_BARO_STD", "L:S_MIP_ISFD_BARO_BUTTON",
                    "L:B_MIP_ISFD_LS", "L:S_MIP_ISFD_LS",
                    "L:S_MIP_ISFD_BUGS", "L:S_MIP_ISFD_PLUS", "L:S_MIP_ISFD_MINUS", "L:S_MIP_ISFD_RST",
                    "L:N_MIP_ISFD_BARO", "L:A_MIP_ISFD_BARO",
                    "L:N_STANDBY_ASI_MARKER_1", "L:N_STANDBY_ASI_MARKER_2",
                    "L:N_STANDBY_ASI_MARKER_3", "L:N_STANDBY_ASI_MARKER_4",
                    # additive TCAS / XPDR — must be hot (was only in _EFIS_LVARS → never polled)
                    "L:S_XPDR_MODE", "L:S_XPDR_OPERATION", "L:S_XPDR_ALTREPORTING",
                    "L:S_TCAS_RANGE", "L:A32NX_SWITCH_TCAS_Position",
                    "L:A32NX_TCAS_MODE", "L:A32NX_TCAS_TA_ONLY",
                    "L:N_PED_RMP1_ACTIVE", "L:N_PED_RMP1_STDBY",
                    "L:N_PED_RMP2_ACTIVE", "L:N_PED_RMP2_STDBY",
                    "L:E_PED_RMP1_OUTER", "L:E_PED_RMP1_INNER",
                    "L:E_PED_RMP2_OUTER", "L:E_PED_RMP2_INNER",
                    "L:S_PED_RMP1_POWER", "L:S_PED_RMP2_POWER",
                    "L:I_PED_RMP1_VHF1", "L:I_PED_RMP1_VHF2", "L:I_PED_RMP1_VHF3",
                    "L:I_PED_RMP2_VHF1", "L:I_PED_RMP2_VHF2", "L:I_PED_RMP2_VHF3",
                )
                ultra_memo = (
                    "L:S_OH_SIGNS", "L:S_OH_SIGNS_SMOKING",
                    "L:S_PED_SPLR_ARM", "L:S_SPOILER_ARM",
                    "L:I_PED_AUTO_BRK_LO", "L:I_PED_AUTO_BRK_MED", "L:I_PED_AUTO_BRK_MAX",
                    "L:S_ECAM_TO", "L:N_THR_LIMIT_MODE", "L:N_EWD_THRUST_LIMIT_TYPE",
                    "L:S_WR_PRED_WS", "L:N_THR_LIMIT_EPR",
                    "L:N_MISC_PERF_TO_V1", "L:N_MISC_PERF_TO_VR", "L:N_MISC_PERF_TO_V2",
                    # additive ISIS extras (latches / markers / brightness aliases)
                    "L:B_MIP_ISFD_BUGS", "L:I_MIP_ISFD_BUGS", "L:B_MIP_ISIS_BUGS",
                    "L:I_MIP_ISFD_LS", "L:I_MIP_ISFD_PLUS", "L:I_MIP_ISFD_MINUS", "L:I_MIP_ISFD_RST",
                    "L:N_MIP_ISFD_BUG1", "L:N_MIP_ISFD_BUG2", "L:N_MIP_ISFD_BUG3", "L:N_MIP_ISFD_BUG4",
                    "L:B_MIP_ISFD_ON", "L:N_DISPLAY_BRIGHTNESS_ISIS", "L:A_DISPLAY_BRIGHTNESS_STANDBY",
                    # EFIS CPT filters / needles
                    "L:S_FCU_EFIS1_CSTR", "L:S_FCU_EFIS1_WPT", "L:S_FCU_EFIS1_VORD",
                    "L:S_FCU_EFIS1_NDB", "L:S_FCU_EFIS1_ARPT", "L:S_FCU_EFIS1_OPTION",
                    "L:S_FCU_EFIS1_NAV1", "L:S_FCU_EFIS1_NAV2",
                    "L:S_FCU_EFIS1_ADF1", "L:S_FCU_EFIS1_ADF2",
                    "L:N_FCU_EFIS1_VORADF1", "L:N_FCU_EFIS1_VORADF2",
                    "L:A32NX_EFIS_L_NAVAID_1_MODE", "L:A32NX_EFIS_L_NAVAID_2_MODE",
                    "L:A32NX_EFIS_R_NAVAID_1_MODE", "L:A32NX_EFIS_R_NAVAID_2_MODE",
                    "L:I_FCU_HDG_TRK", "L:S_FCU_TRK_FPA", "L:S_FCU_HDG_TRK",
                    # additive MDA / DH (Fenix / A32NX / MIP)
                    "L:A32NX_FM1_MINIMUM_DESCENT_ALTITUDE", "L:A32NX_FM2_MINIMUM_DESCENT_ALTITUDE",
                    "L:A32NX_FM1_DECISION_HEIGHT", "L:A32NX_FM2_DECISION_HEIGHT",
                    "L:A32NX_DMC_DH_LEFT", "L:A32NX_DMC_DH_RIGHT",
                    "L:N_FCU_MDA", "L:N_FCU_DH", "L:N_MIP_MDA", "L:N_MIP_DH",
                    "L:S_FCU_MDA", "L:S_FCU_DH",
                    # EWD memo / inhibit / OH
                    "L:N_EWD_TO_MEMO", "L:B_EWD_TO_MEMO", "L:N_EWD_LDG_MEMO", "L:B_EWD_LDG_MEMO",
                    "L:B_TO_INHIBIT", "L:B_LDG_INHIBIT", "L:B_CABIN_READY", "L:I_OH_CABIN_READY",
                    "L:S_OH_ANTIICE_ENG1", "L:S_OH_ANTIICE_ENG2", "L:S_OH_ANTIICE_WING",
                    "L:I_OH_ANTIICE_ENG1", "L:I_OH_ANTIICE_ENG2", "L:I_OH_ANTIICE_WING",
                    "L:S_OH_PNEUMATIC_PACK1", "L:S_OH_PNEUMATIC_PACK2",
                    "L:S_MIP_PARKING_BRAKE",
                    "L:I_OH_PNEUMATIC_PACK1_FAULT", "L:I_OH_PNEUMATIC_PACK2_FAULT",
                    "L:I_OH_PNEUMATIC_APU_BLEED", "L:S_OH_PNEUMATIC_APU_BLEED",
                    "L:S_OH_PNEUMATIC_RAM_AIR", "L:I_OH_PNEUMATIC_RAM_AIR",
                    "L:S_OH_PNEUMATIC_X_BLEED", "L:S_OH_PNEUMATIC_CROSS_BLEED",
                    "L:I_MIP_MASTER_WARN_PB", "L:I_MIP_MASTER_CAUT_PB",
                )
                ultra_ecam = (
                    "L:I_ECAM_ENGINE", "L:I_ECAM_BLEED", "L:I_ECAM_CAB_PRESS",
                    "L:I_ECAM_ELEC", "L:I_ECAM_HYD", "L:I_ECAM_FUEL",
                    "L:I_ECAM_APU", "L:I_ECAM_COND", "L:I_ECAM_DOOR",
                    "L:I_ECAM_WHEEL", "L:I_ECAM_FCTL", "L:I_ECAM_STATUS", "L:I_ECAM_ALL",
                    # additive: button latches + doors (+ ALL latch for ECP)
                    "L:S_ECAM_ENGINE", "L:S_ECAM_BLEED", "L:S_ECAM_CAB_PRESS",
                    "L:S_ECAM_ELEC", "L:S_ECAM_HYD", "L:S_ECAM_FUEL",
                    "L:S_ECAM_APU", "L:S_ECAM_COND", "L:S_ECAM_DOOR",
                    "L:S_ECAM_WHEEL", "L:S_ECAM_FCTL", "L:S_ECAM_STATUS",
                    "L:S_ECAM_ALL", "L:S_ECAM_CLR", "L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT",
                    "L:S_ECAM_RCL", "L:S_ECAM_TO",
                    # additive PLAN scroll (MCDU arrows CDU1+CDU2)
                    "L:S_CDU1_KEY_ARROW_UP", "L:S_CDU1_KEY_ARROW_DOWN",
                    "L:S_CDU2_KEY_ARROW_UP", "L:S_CDU2_KEY_ARROW_DOWN",
                    "L:N_MCDU1_FPLN_SCROLL", "L:N_CDU1_FPLN_SCROLL", "L:N_CDU1_PLAN_IDX",
                    "L:N_MCDU_PLAN_WPT",
                    "L:S_DOOR_1_L", "L:S_DOOR_1_R", "L:S_DOOR_2_L", "L:S_DOOR_2_R",
                    "L:S_DOOR_3_L", "L:S_DOOR_3_R", "L:S_DOOR_4_L", "L:S_DOOR_4_R",
                    "L:S_DOOR_FWD_LEFT", "L:S_DOOR_FWD_RIGHT",
                    "L:S_DOOR_AFT_LEFT", "L:S_DOOR_AFT_RIGHT",
                    # Fenix door animations (0=closed, >0 open) + slides
                    "L:A320_door_0", "L:A320_door_1", "L:A320_door_2",
                    "L:A320_door_3", "L:A320_door_4", "L:A320_door_5",
                    "L:A320_slide_0", "L:A320_slide_1", "L:A320_slide_2",
                    "L:A320_slide_3", "L:A320_slide_4", "L:A320_slide_5",
                    "L:A_DOOR_FWD_L", "L:A_DOOR_FWD_R",
                )
                lv3 = {}
                t0ms = int(time.time() * 1000)
                for i, n in enumerate(ultra_hot + ultra_memo + ultra_ecam):
                    if n in lv3:
                        continue
                    try:
                        r = Request([n.encode(), b"Number"], sm3, _time=0, _dec=n, _attemps=1)
                        r.LastData = t0ms - i
                        lv3[n] = r
                    except Exception:
                        pass
                hot = [n for n in ultra_hot if n in lv3]
                memo = [n for n in ultra_memo if n in lv3]
                ecam = [n for n in ultra_ecam if n in lv3]
                i = 0
                print("[live] EFIS ultra worker OK hot=%d memo=%d ecam=%d" % (len(hot), len(memo), len(ecam)), flush=True)
                while not att_stop.is_set() and not self._stop.is_set():
                    # 3/6 EFIS hot, 1/6 memo, 2/6 ECAM page/doors (ECP must feel instant)
                    phase = i % 6
                    if phase < 3 and hot:
                        ln = hot[i % len(hot)]
                    elif phase == 3 and memo:
                        ln = memo[(i // 6) % len(memo)]
                    elif ecam:
                        ln = ecam[i % len(ecam)]
                    else:
                        ln = hot[0] if hot else None
                    r = lv3.get(ln) if ln else None
                    if r is not None:
                        try:
                            r.LastData = 0
                            r.time = 0
                            v = r.value
                            if v is not None:
                                self._lv_cache[ln] = float(v)
                        except Exception:
                            pass
                    if i % 4 == 0:
                        for rn in (
                            "L:N_PED_RMP1_ACTIVE", "L:N_PED_RMP1_STDBY",
                            "L:N_PED_RMP2_ACTIVE", "L:N_PED_RMP2_STDBY",
                            "L:E_PED_RMP1_OUTER", "L:E_PED_RMP1_INNER",
                            "L:E_PED_RMP2_OUTER", "L:E_PED_RMP2_INNER",
                            "L:I_PED_RMP1_VHF1", "L:I_PED_RMP1_VHF2", "L:I_PED_RMP1_VHF3",
                            "L:I_PED_RMP2_VHF1", "L:I_PED_RMP2_VHF2", "L:I_PED_RMP2_VHF3",
                        ):
                            rr = lv3.get(rn)
                            if rr is None:
                                continue
                            try:
                                rr.LastData = 0
                                rr.time = 0
                                rv = rr.value
                                if rv is not None:
                                    self._lv_cache[rn] = float(rv)
                            except Exception:
                                pass
                    i += 1
                    time.sleep(0.0006)
            except Exception as e:
                print("[live] EFIS ultra worker failed:", e, flush=True)
            finally:
                try:
                    if sm4:
                        sm4.exit()
                except Exception:
                    pass
                try:
                    if sm3:
                        sm3.exit()
                except Exception:
                    pass

        def _attitude_worker():
            sm2 = None
            try:
                from SimConnect.RequestList import Request
                att_defs = (
                    ("PLANE_PITCH_DEGREES", b"PLANE PITCH DEGREES", b"Radians"),
                    ("PLANE_BANK_DEGREES", b"PLANE BANK DEGREES", b"Radians"),
                    ("AUTOPILOT_FLIGHT_DIRECTOR_PITCH", b"AUTOPILOT FLIGHT DIRECTOR PITCH", b"Degrees"),
                    ("AUTOPILOT_FLIGHT_DIRECTOR_BANK", b"AUTOPILOT FLIGHT DIRECTOR BANK", b"Degrees"),
                    ("RUDDER_PEDAL_POSITION", b"RUDDER PEDAL POSITION", b"Position"),
                    ("RUDDER_POSITION", b"RUDDER POSITION", b"Position"),
                    ("AIRSPEED_INDICATED", b"AIRSPEED INDICATED", b"Knots"),
                    ("INDICATED_ALTITUDE", b"INDICATED ALTITUDE", b"Feet"),
                    ("VERTICAL_SPEED", b"VERTICAL SPEED", b"feet/minute"),
                    ("PLANE_HEADING_DEGREES_MAGNETIC", b"PLANE HEADING DEGREES MAGNETIC", b"Radians"),
                    ("GROUND_VELOCITY", b"GROUND VELOCITY", b"Knots"),
                    ("AIRSPEED_TRUE", b"AIRSPEED TRUE", b"Knots"),
                    ("PLANE_LATITUDE", b"PLANE LATITUDE", b"Degrees"),
                    ("PLANE_LONGITUDE", b"PLANE LONGITUDE", b"Degrees"),
                    ("GPS_GROUND_MAGNETIC_TRACK", b"GPS GROUND MAGNETIC TRACK", b"Radians"),
                    ("AMBIENT_WIND_DIRECTION", b"AMBIENT WIND DIRECTION", b"Degrees"),
                    ("GENERAL_ENG_THROTTLE_LEVER_POSITION:1", b"GENERAL ENG THROTTLE LEVER POSITION:1", b"Percent"),
                    ("GENERAL_ENG_THROTTLE_LEVER_POSITION:2", b"GENERAL ENG THROTTLE LEVER POSITION:2", b"Percent"),
                    ("AMBIENT_WIND_VELOCITY", b"AMBIENT WIND VELOCITY", b"Knots"),
                    ("TURB_ENG_N1:1", b"TURB ENG N1:1", b"Percent"),
                    ("TURB_ENG_N1:2", b"TURB ENG N1:2", b"Percent"),
                    ("TURB_ENG_N2:1", b"TURB ENG N2:1", b"Percent"),
                    ("TURB_ENG_N2:2", b"TURB ENG N2:2", b"Percent"),
                    ("GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:1", b"GENERAL ENG EXHAUST GAS TEMPERATURE:1", b"Rankine"),
                    ("GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:2", b"GENERAL ENG EXHAUST GAS TEMPERATURE:2", b"Rankine"),
                    ("ENG_FUEL_FLOW_GPH:1", b"ENG FUEL FLOW GPH:1", b"Gallons per hour"),
                    ("ENG_FUEL_FLOW_GPH:2", b"ENG FUEL FLOW GPH:2", b"Gallons per hour"),
                    ("TURB_ENG_PRESSURE_RATIO:1", b"TURB ENG PRESSURE RATIO:1", b"Ratio"),
                    ("TURB_ENG_PRESSURE_RATIO:2", b"TURB ENG PRESSURE RATIO:2", b"Ratio"),
                    ("TURB_ENG_REVERSE_NOZZLE_PERCENT:1", b"TURB ENG REVERSE NOZZLE PERCENT:1", b"Percent"),
                    ("TURB_ENG_REVERSE_NOZZLE_PERCENT:2", b"TURB ENG REVERSE NOZZLE PERCENT:2", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:0", b"INTERACTIVE POINT OPEN:0", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:1", b"INTERACTIVE POINT OPEN:1", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:2", b"INTERACTIVE POINT OPEN:2", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:3", b"INTERACTIVE POINT OPEN:3", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:4", b"INTERACTIVE POINT OPEN:4", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:5", b"INTERACTIVE POINT OPEN:5", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:6", b"INTERACTIVE POINT OPEN:6", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:7", b"INTERACTIVE POINT OPEN:7", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:8", b"INTERACTIVE POINT OPEN:8", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:9", b"INTERACTIVE POINT OPEN:9", b"Percent"),
                    ("INTERACTIVE_POINT_OPEN:10", b"INTERACTIVE POINT OPEN:10", b"Percent"),
                    ("EXIT_OPEN:0", b"EXIT OPEN:0", b"Percent"),
                    ("EXIT_OPEN:1", b"EXIT OPEN:1", b"Percent"),
                    ("EXIT_OPEN:3", b"EXIT OPEN:3", b"Percent"),
                    ("EXIT_OPEN:4", b"EXIT OPEN:4", b"Percent"),
                    ("EXIT_OPEN:5", b"EXIT OPEN:5", b"Percent"),
                    ("EXIT_OPEN:7", b"EXIT OPEN:7", b"Percent"),
                    ("EXIT_OPEN:8", b"EXIT OPEN:8", b"Percent"),
                    ("EXIT_OPEN:9", b"EXIT OPEN:9", b"Percent"),
                    ("EXIT_OPEN:10", b"EXIT OPEN:10", b"Percent"),
                    ("AMBIENT_TEMPERATURE", b"AMBIENT TEMPERATURE", b"Celsius"),
                    ("TOTAL_AIR_TEMPERATURE", b"TOTAL AIR TEMPERATURE", b"Celsius"),
                    ("L:I_OH_ELEC_EXT_PWR_L", b"L:I_OH_ELEC_EXT_PWR_L", b"Number"),
                    ("L:I_OH_ELEC_EXT_PWR_U", b"L:I_OH_ELEC_EXT_PWR_U", b"Number"),
                    ("L:I_OH_ELEC_EXT_PWR_ON", b"L:I_OH_ELEC_EXT_PWR_ON", b"Number"),
                    ("L:I_OH_ELEC_EXT_PWR_AVAIL", b"L:I_OH_ELEC_EXT_PWR_AVAIL", b"Number"),
                    ("EXTERNAL POWER ON", b"EXTERNAL POWER ON", b"Bool"),
                    ("EXTERNAL POWER AVAILABLE", b"EXTERNAL POWER AVAILABLE", b"Bool"),
                    ("RADIO_HEIGHT", b"RADIO HEIGHT", b"Feet"),
                    ("PLANE_ALT_ABOVE_GROUND", b"PLANE ALT ABOVE GROUND", b"Feet"),
                )

                def _on_att(vals, _defs=att_defs):
                    upd = {}
                    for i, (key, _d, _u) in enumerate(_defs):
                        if i < len(vals):
                            upd[key] = vals[i]
                    if upd:
                        with self._aq_lock:
                            self._aq_cache.update(upd)

                sm2 = _open_sim_stream(att_defs, _on_att)
                aq2 = AircraftRequests(sm2, _time=0)
                print("[live] attitude stream on (sim frame)", flush=True)
                mid_names = list(dict.fromkeys((
                    "L:N_FCU_SPEED", "L:N_FCU_HEADING", "L:N_FCU_ALTITUDE", "L:N_FCU_VERTICAL_SPEED",
                    "L:N_FCU_VS", "L:S_FCU_VERTICAL_SPEED",
                    "L:I_FCU_AP1", "L:I_FCU_ATHR",
                    "L:I_FCU_SPEED_MANAGED", "L:I_FCU_HEADING_MANAGED", "L:I_FCU_ALT_MANAGED",
                    "L:I_FCU_EFIS1_FD", "L:I_FCU_EFIS1_WXR", "L:I_ND_WXR",
                    "L:A320_Sound:ENG_1_N1", "L:A320_Sound:ENG_2_N1",
                    "L:A320_Sound:ENG_1_N2", "L:A320_Sound:ENG_2_N2",
                    "L:S_ENG_MASTER_1", "L:S_ENG_MASTER_2",
                    "L:S_MIP_PARKING_BRAKE", "L:S_WR_PRED_WS",
                    "L:S_ECAM_TO", "L:S_ECAM_CLR", "L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT", "L:S_ECAM_RCL",
                ) + self._POWER_LVARS))
                other_names = list(dict.fromkeys((
                    "L:S_PED_RMP1_POWER", "L:S_PED_RMP2_POWER",
                    "L:I_PED_RMP1_VHF1", "L:I_PED_RMP1_VHF2", "L:I_PED_RMP1_VHF3", "L:I_PED_RMP1_SEL",
                    "L:I_PED_RMP2_VHF1", "L:I_PED_RMP2_VHF2", "L:I_PED_RMP2_VHF3", "L:I_PED_RMP2_SEL",
                    "L:N_PED_RMP1_ACTIVE", "L:N_PED_RMP1_STDBY",
                    "L:N_PED_RMP2_ACTIVE", "L:N_PED_RMP2_STDBY",
                )))
                lv2 = {}
                t0ms = int(time.time() * 1000)
                for i, n in enumerate(mid_names + other_names):
                    if n in lv2:
                        continue
                    try:
                        r = Request([n.encode(), b"Number"], sm2, _time=0, _dec=n, _attemps=1)
                        r.LastData = t0ms - i
                        lv2[n] = r
                    except Exception:
                        pass
                i = 0
                print("[live] attitude+ENG SimConnect OK (hot=%d mid=%d)" % (len(att_hot), len(att_cycle)), flush=True)
                while not att_stop.is_set() and not self._stop.is_set():
                    # Attitude arrives on the sim-frame stream. This loop only tops up slower LVars.
                    time.sleep(0.02)
                    # CLR / RCL / T.O CONFIG are momentary. Read them every pass, not in the slow rotation.
                    if i % 2 == 0:
                        for _bn in (
                            "L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT", "L:S_ECAM_CLR",
                            "L:S_ECAM_RCL", "L:S_ECAM_TO",
                            "L:S_OH_ELEC_BAT1", "L:S_OH_ELEC_BAT2",
                        ):
                            _br = lv2.get(_bn)
                            if _br is None:
                                continue
                            try:
                                _br.LastData = 0
                                _br.time = 0
                                _bv = _br.value
                                if _bv is not None:
                                    self._lv_cache[_bn] = float(_bv)
                            except Exception:
                                pass
                    # 7: mid AQ, 8–9: Fenix LVars (hot attitude already read above)
                    phase = i % 10
                    if phase < 0:
                        name = att_hot[i % len(att_hot)]
                        tmp = {}
                        try:
                            self._aq_pull(aq2, name, tmp, force=True)
                        except Exception:
                            pass
                        if tmp:
                            with self._aq_lock:
                                self._aq_cache.update(tmp)
                    elif phase == 7 and att_cycle:
                        name = att_cycle[(i // 10) % len(att_cycle)]
                        tmp = {}
                        try:
                            self._aq_pull(aq2, name, tmp, force=True)
                        except Exception:
                            pass
                        if tmp:
                            with self._aq_lock:
                                self._aq_cache.update(tmp)
                    elif phase == 8 and mid_names:
                        ln = mid_names[(i // 10) % len(mid_names)]
                        r = lv2.get(ln)
                        if r is not None:
                            try:
                                r.LastData = 0
                                r.time = 0
                                v = r.value
                                if v is not None:
                                    self._lv_cache[ln] = float(v)
                            except Exception:
                                pass
                    elif other_names:
                        ln = other_names[(i // 10) % len(other_names)]
                        r = lv2.get(ln)
                        if r is not None:
                            try:
                                r.LastData = 0
                                r.time = 0
                                v = r.value
                                if v is not None:
                                    self._lv_cache[ln] = float(v)
                            except Exception:
                                pass
                    i += 1
                    time.sleep(0.00035)
            except Exception as e:
                print("[live] attitude worker failed:", e, flush=True)
            finally:
                try:
                    if sm2:
                        sm2.exit()
                except Exception:
                    pass

        att_th = threading.Thread(target=_attitude_worker, name="AQAttitude", daemon=True)
        att_th.start()
        efis_th = threading.Thread(target=_efis_ultra_worker, name="EFISUltra", daemon=True)
        efis_th.start()
        eng_th = threading.Thread(target=self._fenix_engine_worker, name="FenixEng", daemon=True)
        eng_th.start()
        bleed_th = threading.Thread(target=self._fenix_bleed_worker, name="FenixBleed", daemon=True)
        bleed_th.start()
        press_th = threading.Thread(target=self._fenix_press_worker, name="FenixPress", daemon=True)
        press_th.start()

        try:
            self._refresh_lv_cache(lvars)
            cached = self._read(aq, lvars)
            self._publish_aq_cache(cached)
            last_deep_t = last_sys_t = last_mid_t = time.time()
            print("[live] WS micro~%dms + mid~%dms; AQ hot + EFIS (deep every %.0fs)" % (
                int(MICRO_DT * 1000), int(SYS_DT * 1000), DEEP_DT), flush=True)
            while not self._stop.is_set():
                loop_t0 = time.perf_counter()
                now = time.time()
                self._drain_rmp_cmds(lvars)
                self._drain_acp_cmds()
                full = False
                send_mid = False
                if (now - last_deep_t) >= DEEP_DT:
                    # Slow LVars only (engines/ECAM) — never the EFIS set (worker owns those)
                    slow = [n for n in lv_names if n not in self._FAST_LVARS]
                    if slow:
                        chunk = slow[lv_rot % len(slow):(lv_rot % len(slow)) + 8]
                        if not chunk:
                            chunk = slow[:8]
                            lv_rot = 0
                        else:
                            lv_rot = (lv_rot + 8) % max(1, len(slow))
                        self._refresh_lv_cache(lvars, chunk)
                    self._patch_fast_lvars_inplace(cached, lvars)
                    self._publish_aq_cache(cached)
                    try:
                        sm.dll.RequestSystemState(sm.hSimConnect, 77, b"FlightPlan")
                    except Exception:
                        pass
                    _publish_fenix_fp(cached)
                    last_deep_t = now
                    last_sys_t = now
                    last_mid_t = now
                    full = True
                else:
                    # MICRO tick: ONLY AQ attitude overlay (cheap) — full LVar patch on mid only
                    self._publish_aq_cache(cached)
                    # FCU heading every tick from the sim-frame stream (not the 80 ms mid gate)
                    _lvf = getattr(self, "_lv_cache", None) or {}
                    _fh = _lvf.get("L:N_FCU_HEADING")
                    if _fh is not None:
                        cached["fcuHdg"] = ((float(_fh) % 360.0) + 360.0) % 360.0
                    if _lvf.get("L:I_FCU_HEADING_MANAGED") is not None:
                        cached["hdgManaged"] = float(_lvf["L:I_FCU_HEADING_MANAGED"]) > 0.5
                    if _lvf.get("L:B_FCU_HEADING_DASHED") is not None:
                        cached["hdgDashed"] = float(_lvf["L:B_FCU_HEADING_DASHED"]) > 0.5
                    # BAT switches every micro tick — ELEC must follow the OH panel at once.
                    if _lvf.get("L:S_OH_ELEC_BAT1") is not None:
                        cached["bat1"] = float(_lvf["L:S_OH_ELEC_BAT1"]) > 0.5
                    if _lvf.get("L:S_OH_ELEC_BAT2") is not None:
                        cached["bat2"] = float(_lvf["L:S_OH_ELEC_BAT2"]) > 0.5
                    for _bk, _src in (
                        ("bat1V", "L:N_ELEC_VOLT_BAT_1"),
                        ("bat2V", "L:N_ELEC_VOLT_BAT_2"),
                        ("bat1A", "L:N_ELEC_AMP_BAT_1"),
                        ("bat2A", "L:N_ELEC_AMP_BAT_2"),
                    ):
                        if _lvf.get(_src) is not None:
                            try:
                                cached[_bk] = float(_lvf[_src])
                            except (TypeError, ValueError):
                                pass
                    _fa = _lvf.get("L:N_FCU_ALTITUDE")
                    if _fa is not None:
                        _fa = float(_fa)
                        # Fenix window is FL-style (100 → 10000 ft) when the raw value is ≤ 450
                        cached["fcuAlt"] = _fa * 100.0 if 0 < _fa <= 450.0 else _fa
                    if _lvf.get("L:N_FCU_VERTICAL_SPEED") is not None or _lvf.get("L:N_FCU_VS") is not None:
                        cached["fcuVs"] = self._pick_fcu_vs(
                            _lvf.get("L:N_FCU_VERTICAL_SPEED"),
                            _lvf.get("L:N_FCU_VS"),
                            _lvf.get("L:S_FCU_VERTICAL_SPEED"),
                        )
                    if _lvf.get("L:S_FCU_VERTICAL_SPEED") is not None:
                        cached["vsMode"] = float(_lvf["L:S_FCU_VERTICAL_SPEED"])
                    if _lvf.get("L:I_FCU_ALT_MANAGED") is not None:
                        cached["altManaged"] = float(_lvf["L:I_FCU_ALT_MANAGED"]) > 0.5
                    _fs = _lvf.get("L:N_FCU_SPEED")
                    if _fs is not None and float(_fs) > 0:
                        cached["fcuSpd"] = float(_fs)
                    if _lvf.get("L:I_FCU_SPEED_MANAGED") is not None:
                        cached["spdManaged"] = float(_lvf["L:I_FCU_SPEED_MANAGED"]) > 0.5
                    # sticky EFIS/IRS/ECP from lv cache without full patch
                    try:
                        if (now - last_mid_t) < SYS_DT:
                            raise StopIteration
                        lv = getattr(self, "_lv_cache", {}) or {}
                        if "L:S_FCU_EFIS1_ND_MODE" in lv and lv["L:S_FCU_EFIS1_ND_MODE"] is not None:
                            cached["ndMode"] = int(round(float(lv["L:S_FCU_EFIS1_ND_MODE"])))
                        if "L:S_FCU_EFIS1_ND_ZOOM" in lv and lv["L:S_FCU_EFIS1_ND_ZOOM"] is not None:
                            z = int(round(float(lv["L:S_FCU_EFIS1_ND_ZOOM"])))
                            cached["ndZoom"] = z
                            cached["ndRange"] = (10, 20, 40, 80, 160, 320)[z] if 0 <= z < 6 else cached.get("ndRange")
                        # EFB Ready / TurnAround soft power + IRS (every micro tick)
                        _ps = str(cached.get("panelState") or get_fenix_panel_state() or "")
                        if _ps:
                            cached["panelState"] = _ps
                        cached["panelIrsReady"] = _panel_state_is_irs_ready(_ps)
                        _a1 = _cache_num(lv, "L:S_OH_NAV_IR1_MODE", cached.get("adirs1"))
                        _a2 = _cache_num(lv, "L:S_OH_NAV_IR2_MODE", cached.get("adirs2"))
                        _a3 = _cache_num(lv, "L:S_OH_NAV_IR3_MODE", cached.get("adirs3"))
                        _aln = (
                            float(lv.get("L:I_OH_NAV_IR1_ALIGN") or 0) > 0.5
                            or float(lv.get("L:I_OH_NAV_IR2_ALIGN") or 0) > 0.5
                            or float(lv.get("L:I_OH_NAV_IR3_ALIGN") or 0) > 0.5
                        )
                        _ir_on = _a1 >= 0.5 or _a2 >= 0.5 or _a3 >= 0.5
                        _ps_now = str(cached.get("panelState") or "")
                        if _panel_state_is_cold(_ps_now) and _a1 < 0.5 and _a2 < 0.5 and _a3 < 0.5:
                            self._irs_cold_latch = False
                        _powered_irs = bool(
                            cached.get("acLive") or cached.get("duPowered")
                            or cached.get("extOnLamp") or cached.get("extPwr")
                        )
                        if _aln or (
                            _panel_state_is_cold(_ps_now)
                            and getattr(self, "_irs_cold_latch", False)
                            and _powered_irs
                            and (_a1 >= 0.5 or _a2 >= 0.5 or _a3 >= 0.5)
                            and not _aln
                        ):
                            # Align lamps are a new flight. Cold and Dark in the EFB name is not.
                            self._irs_cold_latch = False
                        if _panel_state_is_cold(_ps_now) and getattr(self, "_irs_cold_latch", False):
                            _ir_on = False
                            _a1 = _a2 = _a3 = 0.0
                        if _panel_state_is_irs_ready(_ps_now):
                            # EFB Ready is already aligned. Do not wait for the IR LVars.
                            _aln = False
                            _ir_on = True
                            if _a1 < 0.5:
                                _a1 = 1.0
                            if _a2 < 0.5:
                                _a2 = 1.0
                            if _a3 < 0.5:
                                _a3 = 1.0
                            cached["ir1Aligning"] = False
                            cached["ir2Aligning"] = False
                            cached["ir3Aligning"] = False
                            cached["ir1Aligned"] = True
                            cached["ir2Aligned"] = True
                            cached["ir3Aligned"] = True
                            cached["adirsAligned"] = True
                            cached["attValid"] = True
                            cached["hdgValid"] = True
                        cached["adirs1"] = _a1
                        cached["adirs2"] = _a2
                        cached["adirs3"] = _a3
                        # B_EIS stays 1 on some Fenix builds. It must not align an IRS that is OFF.
                        if not _ir_on:
                            cached["attValid"] = False
                            cached["hdgValid"] = False
                            cached["adirsAligned"] = False
                            cached["ir1Aligned"] = False
                            cached["ir2Aligned"] = False
                            cached["ir3Aligned"] = False
                        elif float(lv.get("L:B_EIS_ATT_VALID") or 0) > 0.5:
                            cached["attValid"] = True
                        if _ir_on and float(lv.get("L:B_EIS_HDG_VALID") or 0) > 0.5:
                            cached["hdgValid"] = True
                        _n2a = float(cached.get("n2_1") or 0)
                        _n2b = float(cached.get("n2_2") or 0)
                        _n1a = float(cached.get("n1_1") or 0)
                        _n1b = float(cached.get("n1_2") or 0)
                        # A leftover windmill sits near 18% N1 with N2 near 0. Idle N2 is the running engine.
                        _eng = _n2a >= 50.0 or _n2b >= 50.0 or _n1a >= 24.0 or _n1b >= 24.0
                        _gen = bool(cached.get("gen1") or cached.get("gen2") or cached.get("apuGen")
                                    or cached.get("extPwr") or cached.get("extPwrPb"))
                        _du_lit = (
                            float(lv.get("L:I_DU_PFD_CPT") or 0) > 0.5
                            or float(lv.get("L:B_EWD_ON") or 0) > 0.5
                        )
                        # Cold & Dark wins over a leftover N1 around 18. A running APU keeps the glass on.
                        # EFB "Ready" does not keep the glass on after Fenix has removed the power.
                        _ext_btn = self._ext_button_on()
                        if _ext_btn:
                            cached["extOnLamp"] = True
                            cached["extPwrPb"] = True
                            cached["extPwr"] = True
                            cached["extL"] = True
                        _ext_live = bool(
                            _ext_btn
                            or cached.get("extOnLamp") or cached.get("extL") or cached.get("extPwrPb")
                        )
                        _apu_n = float(lv.get("L:A320_Sound:APU_N1") or cached.get("apuN") or 0)
                        if 0 < _apu_n <= 1.5:
                            _apu_n *= 100.0
                        _apu_up = (
                            _apu_n >= 95.0
                            or float(lv.get("L:I_OH_ELEC_APU_START_U") or 0) > 0.5
                        )
                        _src = bool(_ext_live or _eng or _apu_up or _du_lit)
                        _ready_now = _panel_state_is_irs_ready(_ps)
                        if not hasattr(self, "_ready_was"):
                            self._ready_was = _ready_now
                            self._ready_pwr_t = 0.0
                        elif _ready_now and not self._ready_was:
                            self._ready_pwr_t = time.time()
                        self._ready_was = _ready_now
                        _grace = bool(
                            _ready_now
                            and self._ready_pwr_t
                            and (time.time() - float(self._ready_pwr_t)) < 2.5
                        )
                        if _src or _grace:
                            cached["acLive"] = True
                            cached["coldDark"] = False
                            cached["fenixDuOn"] = True
                            cached["duPowered"] = True
                        else:
                            cached["acLive"] = False
                            cached["coldDark"] = True
                            cached["fenixDuOn"] = False
                            cached["duPowered"] = False
                            cached["gen1"] = False
                            cached["gen2"] = False
                            cached["apuGen"] = False
                            if _panel_state_is_cold(_ps):
                                cached["panelIrsReady"] = False
                        # EFB name "Ready" is not an IRS align. ATT stays invalid until the align bits say so.
                        if _aln:
                            cached["attValid"] = False
                            cached["hdgValid"] = False
                        if lv.get("L:N_FCU_EFIS1_BARO_STD") is not None:
                            cached["std"] = float(lv["L:N_FCU_EFIS1_BARO_STD"]) > 0.5
                        # FCU HDG every micro tick (incl. 000°)
                        if "L:N_FCU_HEADING" in lv and lv["L:N_FCU_HEADING"] is not None:
                            cached["fcuHdg"] = ((float(lv["L:N_FCU_HEADING"]) % 360.0) + 360.0) % 360.0
                        if "L:I_FCU_HEADING_MANAGED" in lv:
                            cached["hdgManaged"] = float(lv["L:I_FCU_HEADING_MANAGED"]) > 0.5
                        if "L:B_FCU_HEADING_DASHED" in lv:
                            cached["hdgDashed"] = float(lv["L:B_FCU_HEADING_DASHED"]) > 0.5
                        elif "hdgManaged" in cached:
                            cached["hdgDashed"] = bool(cached.get("hdgManaged"))
                        # Baro unit + value every micro tick
                        if "L:S_FCU_EFIS1_BARO_MODE" in lv and lv["L:S_FCU_EFIS1_BARO_MODE"] is not None:
                            # Fenix: 0 = inHg, 1 = hPa
                            cached["baroMode"] = 1 if float(lv["L:S_FCU_EFIS1_BARO_MODE"]) >= 0.5 else 0
                            cached["baroUnit"] = "hPa" if cached["baroMode"] == 1 else "inHg"
                        baro_hpa = lv.get("L:N_FCU_EFIS1_BARO_HPA")
                        if baro_hpa is not None and 800.0 <= float(baro_hpa) <= 1100.0:
                            cached["qnh"] = float(baro_hpa)
                        baro_inhg = lv.get("L:N_FCU_EFIS1_BARO_INHG")
                        if baro_inhg is not None and 20.0 <= float(baro_inhg) <= 35.0:
                            cached["baroInHg"] = float(baro_inhg)
                        elif cached.get("qnh") is not None:
                            cached["baroInHg"] = float(cached["qnh"]) * 0.0295299830714
                        # lightweight ECP edge (sticky page) — keeps mid-path logic intact
                        if not hasattr(self, "_ecam_s_prev"):
                            self._ecam_s_prev = {}
                        _emap = (
                            ("L:S_ECAM_ENGINE", "ENG"), ("L:S_ECAM_BLEED", "BLEED"),
                            ("L:S_ECAM_CAB_PRESS", "PRESS"), ("L:S_ECAM_ELEC", "ELEC"),
                            ("L:S_ECAM_HYD", "HYD"), ("L:S_ECAM_FUEL", "FUEL"),
                            ("L:S_ECAM_APU", "APU"), ("L:S_ECAM_COND", "COND"),
                            ("L:S_ECAM_DOOR", "DOOR"), ("L:S_ECAM_WHEEL", "WHEEL"),
                            ("L:S_ECAM_FCTL", "FCTL"), ("L:S_ECAM_STATUS", "STS"),
                        )
                        _hit = None
                        for _ln, _pg in _emap:
                            if _ln not in lv:
                                continue
                            _cur = float(lv[_ln] or 0)
                            _prev = float(self._ecam_s_prev.get(_ln, _cur))
                            self._ecam_s_prev[_ln] = _cur
                            if _cur > _prev + 0.25:
                                _hit = _pg
                                break
                        if _hit:
                            cached["ecamPage"] = _hit
                            self._last_ecam_page = _hit
                            self._ecam_manual_until = time.time() + 1.5
                            self._ecam_all_latched = False
                            self._ecam_lamp = _hit
                            self._ecam_lamp_n = 99
                        elif getattr(self, "_last_ecam_page", None):
                            cached["ecamPage"] = self._last_ecam_page
                    except Exception:
                        pass
                    if (now - last_mid_t) >= SYS_DT:
                        self._patch_fast_lvars_inplace(cached, lvars)
                        _publish_fenix_fp(cached)
                        last_sys_t = now
                        last_mid_t = now
                        send_mid = True
                # EFIS detent and filter lamps every tick (the mid gate was holding the ND).
                _lv_ef = getattr(self, "_lv_cache", {}) or {}

                def _efis_on(suffix, _lv=_lv_ef):
                    i_name = "L:I_FCU_EFIS1_" + suffix
                    a_name = "L:A_FCU_EFIS1_" + suffix
                    s_name = "L:S_FCU_EFIS1_" + suffix
                    if i_name in _lv and _lv[i_name] is not None and float(_lv[i_name]) > 0.5:
                        return True
                    if a_name in _lv and _lv[a_name] is not None and float(_lv[a_name]) > 0.5:
                        return True
                    if s_name in _lv and _lv[s_name] is not None:
                        sv = float(_lv[s_name])
                        if 0.5 < sv <= 1.5:
                            return True
                    return False

                if _lv_ef.get("L:S_FCU_EFIS1_ND_MODE") is not None:
                    cached["ndMode"] = int(round(float(_lv_ef["L:S_FCU_EFIS1_ND_MODE"])))
                if _lv_ef.get("L:S_FCU_EFIS1_ND_ZOOM") is not None:
                    _z = int(round(float(_lv_ef["L:S_FCU_EFIS1_ND_ZOOM"])))
                    cached["ndZoom"] = _z
                    if 0 <= _z < 6:
                        cached["ndRange"] = (10, 20, 40, 80, 160, 320)[_z]
                if any(
                    k.startswith("L:I_FCU_EFIS1_") or k.startswith("L:A_FCU_EFIS1_")
                    or k.startswith("L:S_FCU_EFIS1_") or k.startswith("L:I_ND_WXR")
                    for k in _lv_ef
                ):
                    cached["ndCstr"] = _efis_on("CSTR")
                    cached["ndWpt"] = _efis_on("WPT")
                    cached["ndVord"] = _efis_on("VORD")
                    cached["ndNdb"] = _efis_on("NDB")
                    cached["ndArpt"] = _efis_on("ARPT")
                    cached["ndWxr"] = self._press_latch(
                        "_wxr_latch", "L:S_FCU_EFIS1_WXR", "L:I_FCU_EFIS1_WXR"
                    ) or _efis_on("WXR") or (
                        _lv_ef.get("L:I_ND_WXR") is not None and float(_lv_ef.get("L:I_ND_WXR") or 0) > 0.5
                    )
                cached["terrOnNd"] = self._compute_terr_on_nd(None)
                cached["ls"] = self._captain_ls()
                cached["ndNav1"] = self._navaid_mode(1, None)
                cached["ndNav2"] = self._navaid_mode(2, None)
                # TCAS / XPDR every tick (was stuck at 0 — LVar never in ultra worker)
                if _lv_ef.get("L:S_XPDR_MODE") is not None:
                    cached["xpdrMode"] = int(round(float(_lv_ef["L:S_XPDR_MODE"])))
                if _lv_ef.get("L:S_XPDR_OPERATION") is not None:
                    cached["xpdrOp"] = int(round(float(_lv_ef["L:S_XPDR_OPERATION"])))
                if _lv_ef.get("L:S_XPDR_ALTREPORTING") is not None:
                    cached["xpdrAltRptg"] = float(_lv_ef["L:S_XPDR_ALTREPORTING"]) > 0.5
                if _lv_ef.get("L:S_TCAS_RANGE") is not None:
                    cached["tcasRange"] = int(round(float(_lv_ef["L:S_TCAS_RANGE"])))
                cached["taOnly"] = self._compute_ta_only(None, cached)
                cached["terrOnNd"] = self._compute_terr_on_nd(None)
                # Route, Fenix EWD lines and ISIS every tick — not behind the 80 ms mid gate
                _publish_fenix_fp(cached)
                self._apply_ecam_keys(cached)
                _eng_up = (
                    float(cached.get("n2_1") or 0) >= 50.0
                    or float(cached.get("n2_2") or 0) >= 50.0
                    or float(cached.get("n1_1") or 0) >= 24.0
                    or float(cached.get("n1_2") or 0) >= 24.0
                    or bool(cached.get("gen1") or cached.get("gen2") or cached.get("apuGen"))
                )
                self._note_du_power(bool(cached.get("duPowered")), _eng_up)
                cached["selfTestToken"] = int(getattr(self, "_self_test_token", 0))
                self._apply_fenix_engine(cached)
                self._apply_fenix_ewd_lines(cached)
                # Same tick as PFD/ND. The 80 ms mid patch was holding the message change.
                self._fill_ewd_buffers(
                    cached,
                    align_minutes=int(cached.get("alignMinutes") or 0),
                    aligning=bool(
                        cached.get("ir1Aligning") or cached.get("ir2Aligning") or cached.get("ir3Aligning")
                    ),
                )
                self._fill_sd_status(cached)
                self._fill_isis_block(cached)
                # Knobs and FMA lights every tick. The 80 ms patch was holding the brightness.
                _lvb = getattr(self, "_lv_cache", {}) or {}
                _b_nd = self._du_bright("L:A_DISPLAY_BRIGHTNESS_CI_OUTER", "L:N_DISPLAY_BRIGHTNESS_CI")
                if _b_nd is None:
                    _b_nd = self._du_bright("L:A_DISPLAY_BRIGHTNESS_CI", "L:N_DISPLAY_BRIGHTNESS_CI")
                _b_nd_fo = self._du_bright("L:A_DISPLAY_BRIGHTNESS_FI_OUTER", "L:N_DISPLAY_BRIGHTNESS_FI")
                if _b_nd_fo is None:
                    _b_nd_fo = self._du_bright("L:A_DISPLAY_BRIGHTNESS_FI", "L:N_DISPLAY_BRIGHTNESS_FI")
                for _bk, _bv in (
                    ("pfdBright", self._du_bright("L:A_DISPLAY_BRIGHTNESS_CO", "L:N_DISPLAY_BRIGHTNESS_CO")),
                    ("ndBright", _b_nd),
                    ("pfdBrightFo", self._du_bright("L:A_DISPLAY_BRIGHTNESS_FO", "L:N_DISPLAY_BRIGHTNESS_FO")),
                    ("ndBrightFo", _b_nd_fo),
                    ("ecamBrightU", self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_U", "L:N_DISPLAY_BRIGHTNESS_ECAM_U")),
                    ("ecamBrightL", self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_L", "L:N_DISPLAY_BRIGHTNESS_ECAM_L")),
                ):
                    if _bv is not None:
                        cached[_bk] = _bv
                if "L:I_FCU_ATHR" in _lvb:
                    cached["athr"] = float(_lvb["L:I_FCU_ATHR"]) > 0.5
                if "L:I_FCU_AP1" in _lvb:
                    cached["ap1"] = float(_lvb["L:I_FCU_AP1"]) > 0.5
                if "L:I_FCU_AP2" in _lvb:
                    cached["ap2"] = float(_lvb["L:I_FCU_AP2"]) > 0.5
                if "L:I_FCU_EXPED" in _lvb:
                    cached["exped"] = float(_lvb["L:I_FCU_EXPED"]) > 0.5
                if "L:I_FCU_EFIS1_FD" in _lvb:
                    cached["fd"] = float(_lvb["L:I_FCU_EFIS1_FD"]) > 0.5
                # Throttle detent on the same tick as the PFD. 0..5 is the Fenix gate, above that is percent.
                _aq = getattr(self, "_aq_cache", {}) or {}
                try:
                    _t1 = float(_aq.get("GENERAL_ENG_THROTTLE_LEVER_POSITION:1") or cached.get("tla1") or 0)
                    _t2 = float(_aq.get("GENERAL_ENG_THROTTLE_LEVER_POSITION:2") or cached.get("tla2") or 0)
                except (TypeError, ValueError):
                    _t1 = _t2 = 0.0
                cached["tla1"] = _t1
                cached["tla2"] = _t2
                _tl = max(_t1, _t2)
                # 0/2/3/4/5 are the Fenix gates. 5.4 is a percent near idle, not the TOGA gate.
                _gate = None
                for _gv, _gn in ((0.0, "IDLE"), (2.0, "IDLE"), (3.0, "CL"), (4.0, "FLX"), (5.0, "TOGA")):
                    if abs(_tl - _gv) <= 0.15:
                        _gate = _gn
                        break
                if _tl < -0.2:
                    cached["thrLim"] = "MREV"
                elif _gate is not None and _tl <= 6.0:
                    cached["thrLim"] = _gate
                elif _tl >= 90.0:
                    cached["thrLim"] = "TOGA"
                elif _tl >= 75.0:
                    cached["thrLim"] = "FLX"
                elif _tl >= 40.0:
                    cached["thrLim"] = "CL"
                else:
                    cached["thrLim"] = "IDLE"
                # EWD corner is the thrust-limit mode, not the lever detent the PFD uses.
                _lim_raw = None
                _lv_lim = getattr(self, "_lv_cache", {}) or {}
                if _lv_lim.get("L:N_EWD_THRUST_LIMIT_TYPE") is not None:
                    _lim_raw = _lv_lim.get("L:N_EWD_THRUST_LIMIT_TYPE")
                elif _lv_lim.get("L:N_THR_LIMIT_MODE") is not None:
                    _lim_raw = _lv_lim.get("L:N_THR_LIMIT_MODE")
                _lim_map = {0: "IDLE", 1: "CL", 2: "MCT", 3: "FLX", 4: "TOGA", 5: "MREV"}
                if _lim_raw is not None:
                    try:
                        _lim_i = int(round(float(_lim_raw)))
                    except (TypeError, ValueError):
                        _lim_i = 0
                    # 0 is unset on this aircraft. Do not paint that as IDL.
                    cached["ewdLimitMode"] = _lim_map.get(_lim_i, "") if _lim_i in _lim_map and _lim_i != 0 else ""
                self._update_plan_focus(cached)
                data = cached
                frames += 1
                # additive latency stamp BEFORE broadcast (client ?latdbg=1)
                data["_srvTs"] = now
                if now - t0 >= 1.0:
                    hz = frames
                    frames = 0
                    t0 = now
                else:
                    hz = _live_state.get("hz", 0)
                title = str(data.get("title") or "")
                if "fenix" in title.lower():
                    ac = "fenix"
                elif "myown" in title.lower() or "my-own" in title.lower() or "customjet" in title.lower():
                    ac = "myown"
                else:
                    ac = "unknown"
                snap = {
                    "connected": True,
                    "error": "",
                    "hz": hz,
                    "aircraft": ac,
                    "title": title,
                    "ts": now,
                    "data": data,
                }
                try:
                    _nlat = float(data.get("lat") or 0)
                    _nlon = float(data.get("lon") or 0)
                    _nrng = float(data.get("ndRange") or 40)
                except (TypeError, ValueError):
                    _nlat = _nlon = 0.0
                    _nrng = 40.0
                if abs(_nlat) > 0.2:
                    _set_own(_nlat, _nlon)
                    _pack = _nav_pack_now()
                    if _pack:
                        data["navNear"] = _pack
                    elif (now - getattr(self, "_nav_near_sent", 0.0)) >= 0.4:
                        data["navNear"] = _nav_near_pack(_nlat, _nlon, _nrng)
                        self._nav_near_sent = now
                if (full or send_mid) and (now - getattr(self, "_wxr_sent", 0.0)) >= 0.45:
                    data["wxrCells"] = _wxr_now()
                    self._wxr_sent = now
                with _live_lock:
                    _live_state.update(snap)
                if full:
                    payload = json.dumps(snap, separators=(",", ":")).encode("utf-8")
                elif send_mid:
                    # Fat mid (~20 Hz): EFIS/ECAM/eng — NOT every attitude tick
                    partial_body = {
                        "connected": True, "error": "", "hz": hz, "aircraft": ac,
                        "title": title, "ts": now, "partial": True,
                        "data": {
                            "_srvTs": now,
                            "ias": data.get("ias"), "alt": data.get("alt"), "vs": data.get("vs"),
                            "hdg": data.get("hdg"), "pitch": data.get("pitch"), "bank": data.get("bank"),
                            "fdPitch": data.get("fdPitch"), "fdBank": data.get("fdBank"),
                            "rud": data.get("rud"), "rudderPedal": data.get("rudderPedal"),
                            "track": data.get("track"),
                            "lat": data.get("lat"), "lon": data.get("lon"),
                            "traffic": _traffic_now(),
                            "ndCstr": data.get("ndCstr"), "ndWpt": data.get("ndWpt"),
                            "ndVord": data.get("ndVord"), "ndNdb": data.get("ndNdb"),
                            "ndArpt": data.get("ndArpt"), "ndWxr": data.get("ndWxr"),
                            "ndMode": data.get("ndMode"), "ndRange": data.get("ndRange"),
                            "wxrSys": data.get("wxrSys"), "wxrOn": data.get("wxrOn"),
                            "wxrAuto": data.get("wxrAuto"), "wxrMode": data.get("wxrMode"),
                            "wxrModeName": data.get("wxrModeName"), "wxrTilt": data.get("wxrTilt"),
                            "wxrTest": data.get("wxrTest"), "terrOnNd": data.get("terrOnNd"),
                            "gs": data.get("gs"), "tas": data.get("tas"), "mach": data.get("mach"),
                            "accelZ": data.get("accelZ"),
                            "windDir": data.get("windDir"), "windVel": data.get("windVel"),
                            "onGround": data.get("onGround"),
                            "slip": data.get("slip"),
                            "markerOm": data.get("markerOm"), "markerMm": data.get("markerMm"),
                            "markerIm": data.get("markerIm"),
                            "acLive": data.get("acLive"),
                            "fenixDuOn": data.get("fenixDuOn"), "coldDark": data.get("coldDark"),
                            "attValid": data.get("attValid"), "hdgValid": data.get("hdgValid"),
                            "adirs1": data.get("adirs1"), "adirs2": data.get("adirs2"), "adirs3": data.get("adirs3"),
                            "ir1Aligning": data.get("ir1Aligning"), "ir2Aligning": data.get("ir2Aligning"),
                            "ir3Aligning": data.get("ir3Aligning"),
                            "ir1Aligned": data.get("ir1Aligned"), "ir2Aligned": data.get("ir2Aligned"),
                            "ir3Aligned": data.get("ir3Aligned"), "adirsAligned": data.get("adirsAligned"),
                            "alignLeftMs": data.get("alignLeftMs"),
                            "alignMinutes": data.get("alignMinutes"),
                            "v1": data.get("v1"), "vr": data.get("vr"), "v2": data.get("v2"),
                            "vls": data.get("vls"), "vmax": data.get("vmax"), "vf": data.get("vf"),
                            "vsSpd": data.get("vsSpd"), "vgreen": data.get("vgreen"),
                            "fcuSpd": data.get("fcuSpd"), "fcuHdg": data.get("fcuHdg"),
                            "fcuAlt": data.get("fcuAlt"), "fcuVs": data.get("fcuVs"),
                            "vsMode": data.get("vsMode"),
                            "fd": data.get("fd"), "ap1": data.get("ap1"), "ap2": data.get("ap2"),
                            "athr": data.get("athr"),
                            "ndMode": data.get("ndMode"), "ndRange": data.get("ndRange"),
                            "ndZoom": data.get("ndZoom"),
                            "ndWxr": data.get("ndWxr"), "ls": data.get("ls"),
                            "ndCstr": data.get("ndCstr"), "ndWpt": data.get("ndWpt"),
                            "ndVord": data.get("ndVord"), "ndNdb": data.get("ndNdb"),
                            "ndArpt": data.get("ndArpt"),
                            "navNear": data.get("navNear"),
                            "wxrCells": data.get("wxrCells"),
                            "ndNav1": data.get("ndNav1"), "ndNav2": data.get("ndNav2"),
                            "ndNav1": data.get("ndNav1"), "ndNav2": data.get("ndNav2"),
                            "efisRMode": data.get("efisRMode"), "efisRZoom": data.get("efisRZoom"),
                            "efisRBaroMode": data.get("efisRBaroMode"),
                            "efisRBaroHpa": data.get("efisRBaroHpa"), "efisRBaroInhg": data.get("efisRBaroInhg"),
                            "efisRStd": data.get("efisRStd"), "efisRFd": data.get("efisRFd"),
                            "efisRLs": data.get("efisRLs"),
                            "efisRCstr": data.get("efisRCstr"), "efisRWpt": data.get("efisRWpt"),
                            "efisRVord": data.get("efisRVord"), "efisRNdb": data.get("efisRNdb"),
                            "efisRArpt": data.get("efisRArpt"),
                            "efisRNav1": data.get("efisRNav1"), "efisRNav2": data.get("efisRNav2"),
                            "terrOnNd": data.get("terrOnNd"),
                            "fplnFocusIdx": data.get("fplnFocusIdx"),
                            "fplnScroll": data.get("fplnScroll"),
                            "hdgTrkMode": data.get("hdgTrkMode"),
                            "fpa": data.get("fpa"), "drift": data.get("drift"),
                            "mda": data.get("mda"), "dh": data.get("dh"),
                            "toMemo": data.get("toMemo"), "ldgMemo": data.get("ldgMemo"),
                            "toInhibit": data.get("toInhibit"), "ldgInhibit": data.get("ldgInhibit"),
                            "cabinReady": data.get("cabinReady"),
                            "antiIceEng1": data.get("antiIceEng1"), "antiIceEng2": data.get("antiIceEng2"),
                            "antiIceWing": data.get("antiIceWing"),
                            "pack1Off": data.get("pack1Off"), "pack2Off": data.get("pack2Off"),
                            "masterWarn": data.get("masterWarn"), "masterCaut": data.get("masterCaut"),
                            "apuBleedOn": data.get("apuBleedOn"),
                            "std": data.get("std"), "spdManaged": data.get("spdManaged"),
                            "hdgManaged": data.get("hdgManaged"), "hdgDashed": data.get("hdgDashed"),
                            "altManaged": data.get("altManaged"),
                            "extPwr": data.get("extPwr"), "extPwrPb": data.get("extPwrPb"),
                            "extAvail": data.get("extAvail"),
                            "bat1": data.get("bat1"), "bat2": data.get("bat2"),
                            "magVar": data.get("magVar"),
                            "vor1Freq": data.get("vor1Freq"), "vor1Ident": data.get("vor1Ident"),
                            "vor1Dme": data.get("vor1Dme"), "vor1Crs": data.get("vor1Crs"),
                            "vor1Has": data.get("vor1Has"), "vor1RelBrg": data.get("vor1RelBrg"),
                            "vor2Freq": data.get("vor2Freq"), "vor2Ident": data.get("vor2Ident"),
                            "vor2Dme": data.get("vor2Dme"), "vor2Crs": data.get("vor2Crs"),
                            "vor2Has": data.get("vor2Has"), "vor2RelBrg": data.get("vor2RelBrg"),
                            "adf1RelBrg": data.get("adf1RelBrg"), "adf2RelBrg": data.get("adf2RelBrg"),
                            "adf1Freq": data.get("adf1Freq"), "adf2Freq": data.get("adf2Freq"),
                            "adf1Ident": data.get("adf1Ident"), "adf2Ident": data.get("adf2Ident"),
                            "gpsPrimary": data.get("gpsPrimary"),
                            "ilsIdx": data.get("ilsIdx"), "ilsFreq": data.get("ilsFreq"),
                            "ilsIdent": data.get("ilsIdent"), "ilsDme": data.get("ilsDme"),
                            "ilsCrs": data.get("ilsCrs"),
                            "locDev": data.get("locDev"), "gsDev": data.get("gsDev"),
                            "hasLoc": data.get("hasLoc"), "hasGs": data.get("hasGs"),
                            "qnh": data.get("qnh"), "baroMode": data.get("baroMode"),
                            "baroUnit": data.get("baroUnit"), "baroInHg": data.get("baroInHg"),
                            "fobKg": data.get("fobKg"),
                            "planeAlt": data.get("planeAlt"), "radioAlt": data.get("radioAlt"),
                            "n1_1": data.get("n1_1"), "n1_2": data.get("n1_2"),
                            "n2_1": data.get("n2_1"), "n2_2": data.get("n2_2"),
                            "egt_1": data.get("egt_1"), "egt_2": data.get("egt_2"),
                            "ff_1": data.get("ff_1"), "ff_2": data.get("ff_2"),
                            "epr_1": data.get("epr_1"), "epr_2": data.get("epr_2"),
                            "eprMode": data.get("eprMode"),
                            "eprTarget": data.get("eprTarget"),
                            "fuelUsedKg": data.get("fuelUsedKg"),
                            "satC": data.get("satC"), "tatC": data.get("tatC"),
                            "tatValid": data.get("tatValid"),
                            "selfTestToken": data.get("selfTestToken"),
                            "fuelUsed1": data.get("fuelUsed1"), "fuelUsed2": data.get("fuelUsed2"),
                            "oilQt1": data.get("oilQt1"), "oilQt2": data.get("oilQt2"),
                            "oilPsi1": data.get("oilPsi1"), "oilPsi2": data.get("oilPsi2"),
                            "oilC1": data.get("oilC1"), "oilC2": data.get("oilC2"),
                            "vibN1_1": data.get("vibN1_1"), "vibN1_2": data.get("vibN1_2"),
                            "vibN2_1": data.get("vibN2_1"), "vibN2_2": data.get("vibN2_2"),
                            "cabAlt": data.get("cabAlt"), "cabVs": data.get("cabVs"),
                            "deltaP": data.get("deltaP"),
                            "ail": data.get("ail"), "elev": data.get("elev"), "rud": data.get("rud"),
                            "gearL": data.get("gearL"), "gearN": data.get("gearN"), "gearR": data.get("gearR"),
                            "splrPos": data.get("splrPos"),
                            "brkPedL": data.get("brkPedL"), "brkPedR": data.get("brkPedR"),
                            "stickPitch": data.get("stickPitch"), "stickBank": data.get("stickBank"),
                            "pitchTrim": data.get("pitchTrim"),
                            "elac1": data.get("elac1"), "elac2": data.get("elac2"),
                            "sec1": data.get("sec1"), "sec2": data.get("sec2"), "sec3": data.get("sec3"),
                            "elac1Flt": data.get("elac1Flt"), "elac2Flt": data.get("elac2Flt"),
                            "sec1Flt": data.get("sec1Flt"), "sec2Flt": data.get("sec2Flt"), "sec3Flt": data.get("sec3Flt"),
                            "ac1V": data.get("ac1V"), "ac2V": data.get("ac2V"), "acEssV": data.get("acEssV"),
                            "fuelTempL": data.get("fuelTempL"), "fuelTempR": data.get("fuelTempR"),
                            "ramAir": data.get("ramAir"), "xBleed": data.get("xBleed"),
                            "fanAir1": data.get("fanAir1"), "fanAir2": data.get("fanAir2"),
                            "packTemp1": data.get("packTemp1"), "packTemp2": data.get("packTemp2"),
                            "compTemp1": data.get("compTemp1"), "compTemp2": data.get("compTemp2"),
                            "bleedPsi1": data.get("bleedPsi1"), "bleedPsi2": data.get("bleedPsi2"),
                            "precooler1": data.get("precooler1"), "precooler2": data.get("precooler2"),
                            "gwKg": data.get("gwKg"),
                            "ecamWarnings": data.get("ecamWarnings"),
                            "ewdLeft": data.get("ewdLeft"), "ewdRight": data.get("ewdRight"),
                            "doorFwdL": data.get("doorFwdL"), "doorFwdR": data.get("doorFwdR"),
                            "doorAftL": data.get("doorAftL"), "doorAftR": data.get("doorAftR"),
                            "doorCargoFwd": data.get("doorCargoFwd"), "doorCargoAft": data.get("doorCargoAft"),
                            "doorBulk": data.get("doorBulk"), "doors": data.get("doors"),
                            "locDev": data.get("locDev"), "gsDev": data.get("gsDev"),
                            "hasLoc": data.get("hasLoc"), "hasGs": data.get("hasGs"),
                            "isis": data.get("isis"),
                            "isisQnh": data.get("isisQnh"), "isisStd": data.get("isisStd"),
                            "isisLs": data.get("isisLs"), "isisBugs": data.get("isisBugs"),
                            "isisBrightness": data.get("isisBrightness"),
                            "flapsHandle": data.get("flapsHandle"),
                            "eng1Master": data.get("eng1Master"), "eng2Master": data.get("eng2Master"),
                            "gen1": data.get("gen1"), "gen2": data.get("gen2"),
                            "ecamPage": data.get("ecamPage"), "ecamAll": data.get("ecamAll"),
                            "seatBelts": data.get("seatBelts"), "noSmoke": data.get("noSmoke"),
                            "parkBrk": data.get("parkBrk"), "splrsArm": data.get("splrsArm"),
                            "autoBrk": data.get("autoBrk"), "toConfig": data.get("toConfig"),
                            "thrLim": data.get("thrLim"), "ewdLimitMode": data.get("ewdLimitMode"),
                            "tla1": data.get("tla1"), "tla2": data.get("tla2"),
                            "rev1": data.get("rev1"), "rev2": data.get("rev2"),
                            "wxrPws": data.get("wxrPws"),
                            # additive: WXR pedestal must ride mid (was full-only → stuck WXR OFF)
                            "wxrSys": data.get("wxrSys"), "wxrMode": data.get("wxrMode"),
                            "wxrModeName": data.get("wxrModeName"), "wxrTilt": data.get("wxrTilt"),
                            "wxrTest": data.get("wxrTest"), "wxrOn": data.get("wxrOn"),
                            "wxrAuto": data.get("wxrAuto"), "wxrMultiscan": data.get("wxrMultiscan"),
                            "xpdrMode": data.get("xpdrMode"), "xpdrOp": data.get("xpdrOp"),
                            "xpdrAltRptg": data.get("xpdrAltRptg"), "tcasRange": data.get("tcasRange"),
                            "taOnly": data.get("taOnly"),
                            "fpCount": data.get("fpCount"), "fpActiveIdx": data.get("fpActiveIdx"),
                            "fpActiveIdxExact": data.get("fpActiveIdxExact"),
                            "fpOrigin": data.get("fpOrigin"), "fpDest": data.get("fpDest"),
                            "fpSource": data.get("fpSource"),
                            "vhf1Active": data.get("vhf1Active"), "vhf1Stby": data.get("vhf1Stby"),
                            "vhf2Active": data.get("vhf2Active"), "vhf2Stby": data.get("vhf2Stby"),
                            "vhf3Active": data.get("vhf3Active"), "vhf3Stby": data.get("vhf3Stby"),
                            "rmp1On": data.get("rmp1On"), "rmp1Mode": data.get("rmp1Mode"),
                            "rmp1Sel": data.get("rmp1Sel"), "rmp1Active": data.get("rmp1Active"),
                            "rmp1Stby": data.get("rmp1Stby"),
                            "rmp2On": data.get("rmp2On"), "rmp2Mode": data.get("rmp2Mode"),
                            "rmp2Sel": data.get("rmp2Sel"), "rmp2Active": data.get("rmp2Active"),
                            "rmp2Stby": data.get("rmp2Stby"),
                        },
                    }
                    legs = data.get("fpLegsExact") or data.get("fpLegs") or []
                    fp_hash = "|".join(
                        "%s:%.4f:%.4f" % (
                            str(lg.get("ident") or ""),
                            float(lg.get("lat") or 0),
                            float(lg.get("lon") or 0),
                        )
                        for lg in (legs[:40] if isinstance(legs, list) else [])
                    )
                    fp_sig = (
                        data.get("fpCount"), data.get("fpActiveIdx"),
                        data.get("fpActiveIdxExact"), data.get("fpSource"),
                        len(legs), data.get("fpOrigin"), data.get("fpDest"),
                        data.get("fpRoute"), fp_hash,
                    )
                    if (
                        fp_sig != getattr(self, "_last_fp_sig", None)
                        or (now - getattr(self, "_last_fp_send", 0.0)) >= 0.35
                    ):
                        self._last_fp_sig = fp_sig
                        self._last_fp_send = now
                        partial_body["data"]["fpLegs"] = data.get("fpLegs") or legs
                        partial_body["data"]["fpLegsExact"] = data.get("fpLegsExact") or legs
                        partial_body["data"]["fpRoute"] = data.get("fpRoute")
                    payload = json.dumps(partial_body, separators=(",", ":")).encode("utf-8")
                else:
                    # MICRO: kinematics + ND GS/TAS/wind (IRS/power/ECAM still mid)
                    micro = {
                        "connected": True, "error": "", "hz": hz, "aircraft": ac,
                        "title": title, "ts": now, "partial": True, "micro": True,
                        "data": {
                            "ias": data.get("ias"), "alt": data.get("alt"), "vs": data.get("vs"),
                            "hdg": data.get("hdg"), "pitch": data.get("pitch"), "bank": data.get("bank"),
                            "fdPitch": data.get("fdPitch"), "fdBank": data.get("fdBank"),
                            "rud": data.get("rud"), "rudderPedal": data.get("rudderPedal"),
                            "track": data.get("track"),
                            "lat": data.get("lat"), "lon": data.get("lon"),
                            "traffic": _traffic_now(),
                            "ndCstr": data.get("ndCstr"), "ndWpt": data.get("ndWpt"),
                            "ndVord": data.get("ndVord"), "ndNdb": data.get("ndNdb"),
                            "ndArpt": data.get("ndArpt"), "ndWxr": data.get("ndWxr"),
                            "ndMode": data.get("ndMode"), "ndRange": data.get("ndRange"),
                            "wxrSys": data.get("wxrSys"), "wxrOn": data.get("wxrOn"),
                            "wxrAuto": data.get("wxrAuto"), "wxrMode": data.get("wxrMode"),
                            "wxrModeName": data.get("wxrModeName"), "wxrTilt": data.get("wxrTilt"),
                            "wxrTest": data.get("wxrTest"), "terrOnNd": data.get("terrOnNd"),
                            "gs": data.get("gs"), "tas": data.get("tas"), "mach": data.get("mach"),
                            "accelZ": data.get("accelZ"), "slip": data.get("slip"),
                            "windDir": data.get("windDir"), "windVel": data.get("windVel"),
                            "radioAlt": data.get("radioAlt"),
                            "fpa": data.get("fpa"), "drift": data.get("drift"),
                            "hdgTrkMode": data.get("hdgTrkMode"),
                            "mda": data.get("mda"), "dh": data.get("dh"),
                            "fcuHdg": data.get("fcuHdg"),
                            "fcuSpd": data.get("fcuSpd"), "spdManaged": data.get("spdManaged"),
                            "fcuAlt": data.get("fcuAlt"), "fcuVs": data.get("fcuVs"),
                            "vsMode": data.get("vsMode"),
                            "thrLim": data.get("thrLim"), "ewdLimitMode": data.get("ewdLimitMode"),
                            "tla1": data.get("tla1"), "tla2": data.get("tla2"),
                            "rev1": data.get("rev1"), "rev2": data.get("rev2"),
                            "ap1": data.get("ap1"), "ap2": data.get("ap2"), "athr": data.get("athr"),
                            "fd": data.get("fd"), "exped": data.get("exped"), "ls": data.get("ls"),
                            "hasLoc": data.get("hasLoc"), "hasGs": data.get("hasGs"),
                            "locDev": data.get("locDev"), "gsDev": data.get("gsDev"),
                            "pfdBright": data.get("pfdBright"), "ndBright": data.get("ndBright"),
                            "pfdBrightFo": data.get("pfdBrightFo"), "ndBrightFo": data.get("ndBrightFo"),
                            "ecamBrightU": data.get("ecamBrightU"), "ecamBrightL": data.get("ecamBrightL"),
                            "fenixDuOn": data.get("fenixDuOn"), "extPwr": data.get("extPwr"),
                            "extPwrPb": data.get("extPwrPb"), "acLive": data.get("acLive"),
                            "coldDark": data.get("coldDark"),
                            "panelIrsReady": data.get("panelIrsReady"),
                            "gen1": data.get("gen1"), "gen2": data.get("gen2"),
                            "apuGen": data.get("apuGen"),
                            "selfTestToken": data.get("selfTestToken"),
                            "tatValid": data.get("tatValid"),
                            "satC": data.get("satC"), "tatC": data.get("tatC"),
                            "attValid": data.get("attValid"), "hdgValid": data.get("hdgValid"),
                            "isisAtt": data.get("isisAtt"),
                            "gpsPrimary": data.get("gpsPrimary"),
                            "adirsAligned": data.get("adirsAligned"),
                            "ir1Aligning": data.get("ir1Aligning"),
                            "ir2Aligning": data.get("ir2Aligning"),
                            "ir3Aligning": data.get("ir3Aligning"),
                            "adirs1": data.get("adirs1"), "adirs2": data.get("adirs2"), "adirs3": data.get("adirs3"),
                            "altManaged": data.get("altManaged"),
                            "hdgManaged": data.get("hdgManaged"), "hdgDashed": data.get("hdgDashed"),
                            "std": data.get("std"), "qnh": data.get("qnh"),
                            "baroMode": data.get("baroMode"), "baroUnit": data.get("baroUnit"),
                            "baroInHg": data.get("baroInHg"),
                            "n1_1": data.get("n1_1"), "n1_2": data.get("n1_2"),
                            "n2_1": data.get("n2_1"), "n2_2": data.get("n2_2"),
                            "egt_1": data.get("egt_1"), "egt_2": data.get("egt_2"),
                            "ff_1": data.get("ff_1"), "ff_2": data.get("ff_2"),
                            "epr_1": data.get("epr_1"), "epr_2": data.get("epr_2"),
                            "eprMode": data.get("eprMode"),
                            "eprTarget": data.get("eprTarget"),
                            "fanAir1": data.get("fanAir1"), "fanAir2": data.get("fanAir2"),
                            "packTemp1": data.get("packTemp1"), "packTemp2": data.get("packTemp2"),
                            "compTemp1": data.get("compTemp1"), "compTemp2": data.get("compTemp2"),
                            "bleedPsi1": data.get("bleedPsi1"), "bleedPsi2": data.get("bleedPsi2"),
                            "precooler1": data.get("precooler1"), "precooler2": data.get("precooler2"),
                            "deltaP": data.get("deltaP"), "cabVs": data.get("cabVs"),
                            "cabAlt": data.get("cabAlt"), "ldgElev": data.get("ldgElev"),
                            "ofv": data.get("ofv"), "pressSys": data.get("pressSys"),
                            "inletValve": data.get("inletValve"), "outletValve": data.get("outletValve"),
                            "bat1": data.get("bat1"), "bat2": data.get("bat2"),
                            "bat1V": data.get("bat1V"), "bat2V": data.get("bat2V"),
                            "bat1A": data.get("bat1A"), "bat2A": data.get("bat2A"),
                            "tr1V": data.get("tr1V"), "tr1A": data.get("tr1A"),
                            "tr2V": data.get("tr2V"), "tr2A": data.get("tr2A"),
                            "gen1Pct": data.get("gen1Pct"), "gen1V": data.get("gen1V"), "gen1Hz": data.get("gen1Hz"),
                            "gen2Pct": data.get("gen2Pct"), "gen2V": data.get("gen2V"), "gen2Hz": data.get("gen2Hz"),
                            "idg1C": data.get("idg1C"), "idg2C": data.get("idg2C"),
                            "extBusV": data.get("extBusV"), "extBusHz": data.get("extBusHz"),
                            "gen1Indic": data.get("gen1Indic"), "gen2Indic": data.get("gen2Indic"),
                            "hydGPsi": data.get("hydGPsi"), "hydBPsi": data.get("hydBPsi"), "hydYPsi": data.get("hydYPsi"),
                            "hydGQty": data.get("hydGQty"), "hydBQty": data.get("hydBQty"), "hydYQty": data.get("hydYQty"),
                            "hydGOn": data.get("hydGOn"), "hydBOn": data.get("hydBOn"), "hydYOn": data.get("hydYOn"),
                            "fuelLo": data.get("fuelLo"), "fuelLi": data.get("fuelLi"), "fuelC": data.get("fuelC"),
                            "fuelRi": data.get("fuelRi"), "fuelRo": data.get("fuelRo"),
                            "fuelUsedInd1": data.get("fuelUsedInd1"), "fuelUsedInd2": data.get("fuelUsedInd2"),
                            "fuelTempL": data.get("fuelTempL"), "fuelTempR": data.get("fuelTempR"),
                            "fuelPumpL1": data.get("fuelPumpL1"), "fuelPumpL2": data.get("fuelPumpL2"),
                            "fuelPumpC1": data.get("fuelPumpC1"), "fuelPumpC2": data.get("fuelPumpC2"),
                            "fuelPumpR1": data.get("fuelPumpR1"), "fuelPumpR2": data.get("fuelPumpR2"),
                            "fuelXferL": data.get("fuelXferL"), "fuelXferR": data.get("fuelXferR"),
                            "fuelFobInd": data.get("fuelFobInd"),
                            "zuluSec": data.get("zuluSec"),
                            "condCab1": data.get("condCab1"), "condCab2": data.get("condCab2"), "condCab3": data.get("condCab3"),
                            "condDuct1": data.get("condDuct1"), "condDuct2": data.get("condDuct2"), "condDuct3": data.get("condDuct3"),
                            "condVlv1": data.get("condVlv1"), "condVlv2": data.get("condVlv2"), "condVlv3": data.get("condVlv3"),
                            "condAftCab": data.get("condAftCab"), "condAftDuct": data.get("condAftDuct"),
                            "oxyPsi": data.get("oxyPsi"),
                            "wheelT1": data.get("wheelT1"), "wheelT2": data.get("wheelT2"),
                            "wheelT3": data.get("wheelT3"), "wheelT4": data.get("wheelT4"),
                            "wheelPnL": data.get("wheelPnL"), "wheelPnR": data.get("wheelPnR"),
                            "wheelP1": data.get("wheelP1"), "wheelP2": data.get("wheelP2"),
                            "wheelP3": data.get("wheelP3"), "wheelP4": data.get("wheelP4"),
                            "splrPos": data.get("splrPos"),
                            "brkPedL": data.get("brkPedL"), "brkPedR": data.get("brkPedR"),
                            "ail": data.get("ail"), "elev": data.get("elev"), "rud": data.get("rud"),
                            "stickPitch": data.get("stickPitch"), "stickBank": data.get("stickBank"),
                            "pitchTrim": data.get("pitchTrim"),
                            "elac1": data.get("elac1"), "elac2": data.get("elac2"),
                            "sec1": data.get("sec1"), "sec2": data.get("sec2"), "sec3": data.get("sec3"),
                            "elac1Flt": data.get("elac1Flt"), "elac2Flt": data.get("elac2Flt"),
                            "sec1Flt": data.get("sec1Flt"), "sec2Flt": data.get("sec2Flt"), "sec3Flt": data.get("sec3Flt"),
                            "ac1V": data.get("ac1V"), "ac2V": data.get("ac2V"), "acEssV": data.get("acEssV"),
                            "fobKg": data.get("fobKg"),
                            "oilQt1": data.get("oilQt1"), "oilQt2": data.get("oilQt2"),
                            "oilPsi1": data.get("oilPsi1"), "oilPsi2": data.get("oilPsi2"),
                            "oilC1": data.get("oilC1"), "oilC2": data.get("oilC2"),
                            "vibN1_1": data.get("vibN1_1"), "vibN1_2": data.get("vibN1_2"),
                            "fuelUsed1": data.get("fuelUsed1"), "fuelUsed2": data.get("fuelUsed2"),
                            "ecamPage": data.get("ecamPage"),
                            "ecamAll": data.get("ecamAll"),
                            "ewdLeft": data.get("ewdLeft"),
                            "ewdRight": data.get("ewdRight"),
                            "ecamWarnings": data.get("ecamWarnings"),
                            "parkBrk": data.get("parkBrk"),
                            "wxrPws": data.get("wxrPws"),
                            "sdStatus": data.get("sdStatus"),
                            "sdInop": data.get("sdInop"),
                            "ndMode": data.get("ndMode"), "ndRange": data.get("ndRange"),
                            "ndZoom": data.get("ndZoom"), "ls": data.get("ls"),
                            "ndCstr": data.get("ndCstr"), "ndWpt": data.get("ndWpt"),
                            "ndVord": data.get("ndVord"), "ndNdb": data.get("ndNdb"),
                            "ndArpt": data.get("ndArpt"),
                            "navNear": data.get("navNear"),
                            "wxrCells": data.get("wxrCells"),
                            "ndNav1": data.get("ndNav1"), "ndNav2": data.get("ndNav2"),
                            "efisRMode": data.get("efisRMode"), "efisRZoom": data.get("efisRZoom"),
                            "efisRBaroMode": data.get("efisRBaroMode"),
                            "efisRBaroHpa": data.get("efisRBaroHpa"), "efisRBaroInhg": data.get("efisRBaroInhg"),
                            "efisRStd": data.get("efisRStd"), "efisRFd": data.get("efisRFd"),
                            "efisRLs": data.get("efisRLs"),
                            "efisRCstr": data.get("efisRCstr"), "efisRWpt": data.get("efisRWpt"),
                            "efisRVord": data.get("efisRVord"), "efisRNdb": data.get("efisRNdb"),
                            "efisRArpt": data.get("efisRArpt"),
                            "efisRNav1": data.get("efisRNav1"), "efisRNav2": data.get("efisRNav2"),
                            "magVar": data.get("magVar"),
                            "rmp1On": data.get("rmp1On"), "rmp1Mode": data.get("rmp1Mode"),
                            "rmp1Active": data.get("rmp1Active"), "rmp1Stby": data.get("rmp1Stby"),
                            "rmp2On": data.get("rmp2On"), "rmp2Mode": data.get("rmp2Mode"),
                            "rmp2Active": data.get("rmp2Active"), "rmp2Stby": data.get("rmp2Stby"),
                            "vhf1Active": data.get("vhf1Active"), "vhf1Stby": data.get("vhf1Stby"),
                            "vhf2Active": data.get("vhf2Active"), "vhf2Stby": data.get("vhf2Stby"),
                            "vhf3Active": data.get("vhf3Active"), "vhf3Stby": data.get("vhf3Stby"),
                            "vor1RelBrg": data.get("vor1RelBrg"), "vor2RelBrg": data.get("vor2RelBrg"),
                            "adf1RelBrg": data.get("adf1RelBrg"), "adf2RelBrg": data.get("adf2RelBrg"),
                            "vor1Ident": data.get("vor1Ident"), "vor2Ident": data.get("vor2Ident"),
                            "vor1Dme": data.get("vor1Dme"), "vor2Dme": data.get("vor2Dme"),
                            "vor1Has": data.get("vor1Has"), "vor2Has": data.get("vor2Has"),
                            "adf1Ident": data.get("adf1Ident"), "adf2Ident": data.get("adf2Ident"),
                            "xpdrMode": data.get("xpdrMode"), "taOnly": data.get("taOnly"),
                            "gpsPrimary": data.get("gpsPrimary"),
                            "onGround": data.get("onGround"),
                            "terrOnNd": data.get("terrOnNd"),
                        },
                    }
                    md = micro["data"]
                    _is = data.get("isis") or {}
                    md["isis"] = {
                        "pitch": data.get("pitch"), "bank": data.get("bank"),
                        "ias": data.get("ias"),
                        # Corrected ISIS altitude. data["alt"] is the captain tape and was
                        # swapping with this value every frame (the height flicker).
                        "alt": _is.get("alt") if _is.get("alt") is not None else data.get("alt"),
                        "qnh": _is.get("qnh"), "std": _is.get("std"),
                        "ls": _is.get("ls"), "bugs": _is.get("bugs"),
                        "bugSpeeds": _is.get("bugSpeeds") or [],
                        "bugSel": _is.get("bugSel"),
                        "bugVal": _is.get("bugVal") or [0, 0, 0, 0, 0, 0],
                        "bugOn": _is.get("bugOn") or [False, False, False, False, False, False],
                        "brightness": _is.get("brightness"),
                        "plus": _is.get("plus"), "minus": _is.get("minus"), "rst": _is.get("rst"),
                        "locDev": _is.get("locDev"), "gsDev": _is.get("gsDev"),
                        "hasLoc": _is.get("hasLoc"), "hasGs": _is.get("hasGs"),
                    }
                    md["isisQnh"] = data.get("isisQnh")
                    md["isisStd"] = data.get("isisStd")
                    md["isisLs"] = data.get("isisLs")
                    md["isisBugs"] = data.get("isisBugs")
                    md["isisBrightness"] = data.get("isisBrightness")
                    md["fplnFocusIdx"] = data.get("fplnFocusIdx")
                    md["fplnScroll"] = data.get("fplnScroll")
                    legs = data.get("fpLegsExact") or data.get("fpLegs") or []
                    fp_hash = "|".join(
                        "%s:%.4f:%.4f" % (
                            str(lg.get("ident") or ""),
                            float(lg.get("lat") or 0),
                            float(lg.get("lon") or 0),
                        )
                        for lg in (legs[:40] if isinstance(legs, list) else [])
                    )
                    fp_sig = (
                        data.get("fpCount"), data.get("fpActiveIdx"),
                        data.get("fpActiveIdxExact"), data.get("fpSource"),
                        len(legs) if isinstance(legs, list) else 0,
                        data.get("fpOrigin"), data.get("fpDest"),
                        data.get("fpRoute"), fp_hash,
                    )
                    if data.get("fpSource") and (
                        fp_sig != getattr(self, "_last_fp_sig", None)
                        or (now - getattr(self, "_last_fp_send", 0.0)) >= 1.0
                    ):
                        self._last_fp_sig = fp_sig
                        self._last_fp_send = now
                        md["fpLegs"] = data.get("fpLegs") or legs
                        md["fpLegsExact"] = data.get("fpLegsExact") or legs
                        md["fpRoute"] = data.get("fpRoute")
                        md["fpOrigin"] = data.get("fpOrigin")
                        md["fpDest"] = data.get("fpDest")
                        md["fpCount"] = data.get("fpCount")
                        md["fpActiveIdx"] = data.get("fpActiveIdx")
                        md["fpActiveIdxExact"] = data.get("fpActiveIdxExact")
                        md["fpSource"] = data.get("fpSource")
                    def _ewd_side(rows):
                        if not isinstance(rows, list):
                            return ""
                        return "|".join(
                            "%s:%s" % (r.get("text") or "", r.get("color") or "")
                            for r in rows[:7]
                        )
                    ewd_sig = _ewd_side(data.get("ewdLeft")) + "#" + _ewd_side(data.get("ewdRight"))
                    self._last_ewd_sig = ewd_sig
                    payload = json.dumps(micro, separators=(",", ":")).encode("utf-8")
                self._broadcast_raw(payload, self._isis_frame(data, hz, ac, now))
                data.pop("navNear", None)
                data.pop("wxrCells", None)
                elapsed = time.perf_counter() - loop_t0
                # ~8 ms micro cadence — fat mid only every SYS_DT
                delay = MICRO_DT - elapsed
                if delay > 0.00015:
                    _precise_sleep(delay)
        finally:
            att_stop.set()
            try:
                if sm:
                    sm.exit()
            except Exception:
                pass
            with _live_lock:
                _live_state["connected"] = False
                _live_state["error"] = "disconnected"
            self._broadcast()
            print("[live] SimConnect disconnected — retrying")
            time.sleep(1.5)

    def _make_lvars(self, sm):
        """Minimal Fenix LVar set — each Request.value is expensive, keep lean."""
        from SimConnect.RequestList import Request
        names = [
            "L:S_OH_ELEC_BAT1", "L:S_OH_ELEC_BAT2", "L:S_OH_ELEC_EXT_PWR",
            "L:S_OH_ELEC_APU_MASTER", "L:S_OH_ELEC_APU_START", "L:S_OH_ELEC_APU_GENERATOR",
            "L:S_OH_ELEC_GEN1", "L:S_OH_ELEC_GEN2", "L:S_OH_PNEUMATIC_APU_BLEED",
            "L:S_ENG_MASTER_1", "L:S_ENG_MASTER_2",
            "L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE",
            "L:I_OH_NAV_IR1_ALIGN", "L:I_OH_NAV_IR2_ALIGN", "L:I_OH_NAV_IR3_ALIGN",
            "L:B_ADIRS_IR1_ALIGNED", "L:B_ADIRS_IR2_ALIGNED", "L:B_ADIRS_IR3_ALIGNED",
            "L:B_ADIRS_ALIGNED", "L:B_EIS_ATT_VALID", "L:B_EIS_HDG_VALID",
            "L:N_ADIRS_ALIGN_TIME", "L:N_OH_NAV_IR_ALIGN_TIME", "L:N_OH_NAV_IR1_ALIGN_TIME",
            "L:N_ADIRS_REMAINING_IR_ALIGNMENT_TIME", "L:N_ADIRS_TIME_TO_NAV",
            "L:N_ADIRS_REMAINING", "L:N_ADIRS_IR1_ALIGN_TIME", "L:N_ADIRS_REMAINING_TIME",
            # additive: Fenix SAT/TAT/GW/FOB (prefer over MSFS ambient when non-zero)
            "L:N_SAT", "L:N_TAT", "L:N_ADIRS_SAT", "L:N_ADIRS_TAT",
            "L:N_EWD_SAT", "L:N_EWD_TAT", "L:N_ISA_SAT", "L:N_ISA_TAT",
            "L:N_GW", "L:N_GROSS_WEIGHT", "L:N_EWD_GW", "L:N_FMGC_GW", "L:N_FOB", "L:N_EWD_FOB",
            "L:I_OH_ELEC_EXT_PWR_L", "L:I_OH_ELEC_EXT_PWR_U",
            "L:I_OH_ELEC_EXT_PWR_ON", "L:I_OH_ELEC_EXT_PWR_AVAIL",
            "L:I_OH_ELEC_APU_START_U",
            "L:I_DU_PFD_CPT", "L:B_EWD_ON",
            "L:N_ELEC_VOLT_BAT_1", "L:N_ELEC_VOLT_BAT_2",
            "L:N_ELEC_VOLT_AC_1", "L:N_ELEC_VOLT_AC_2", "L:N_ELEC_VOLT_AC_ESS",
            "L:N_OH_ELEC_AC1_V", "L:E_OH_ELEC_AC1",
            # MSFS SimVars (not in AircraftRequests) — GPU EXT feed
            "EXTERNAL POWER ON", "EXTERNAL POWER AVAILABLE",
            "L:A320_Sound:APU_N1", "L:A320_Sound:ENG_1_N1", "L:A320_Sound:ENG_2_N1",
            "L:A320_Sound:ENG_1_N2", "L:A320_Sound:ENG_2_N2",
            "L:A320_Sound:ENG_1_EGT", "L:A320_Sound:ENG_2_EGT",
            "L:N_APU_N", "L:N_APU_EGT",
            "L:N_FCU_SPEED", "L:N_FCU_HEADING", "L:N_FCU_ALTITUDE", "L:N_FCU_VERTICAL_SPEED",
            "L:I_FCU_SPEED_MANAGED", "L:I_FCU_HEADING_MANAGED", "L:I_FCU_ALT_MANAGED",
            "L:I_FCU_AP1", "L:I_FCU_AP2", "L:I_FCU_ATHR", "L:I_FCU_LOC",
            "L:I_FCU_EFIS1_FD", "L:S_FCU_EFIS1_LS", "L:I_FCU_EFIS1_WXR", "L:I_ND_WXR",
            "L:S_FCU_EFIS1_ND_MODE", "L:S_FCU_EFIS1_ND_ZOOM", "L:S_FCU_EFIS1_BARO_STD",
            "L:S_FCU_EFIS1_BARO_MODE", "L:N_FCU_EFIS1_BARO_STD",
            "L:N_FCU_EFIS1_BARO_HPA", "L:N_FCU_EFIS1_ND_ZOOM", "L:A_FCU_EFIS1_ND_MODE",
            "L:S_OH_SIGNS", "L:S_OH_SIGNS_SMOKING", "L:S_PED_SPLR_ARM",
            "L:A32NX_HYD_NW_STRG_DISC_ECAM_MEMO", "L:S_HYD_NW_STRG_DISC",
            "L:I_HYD_NW_STRG_DISC", "L:B_NW_STRG_DISC",
            "L:A32NX_COMPANY_MSG_COUNT", "L:N_COMPANY_MSG_COUNT",
            "L:A32NX_NO_SMOKING_MEMO",
            "L:N_THR_LIMIT_MODE", "L:N_EWD_THRUST_LIMIT_TYPE",
            "L:N_MISC_PERF_TO_V1", "L:N_MISC_PERF_TO_VR", "L:N_MISC_PERF_TO_V2",
            "L:N_EIS_VLS", "L:N_EIS_VMAX", "L:N_EIS_VF", "L:N_EIS_VS", "L:N_EIS_VGREEN",
            "L:N_DISPLAY_BRIGHTNESS_CO", "L:N_DISPLAY_BRIGHTNESS_CI",
            "L:N_DISPLAY_BRIGHTNESS_FO", "L:N_DISPLAY_BRIGHTNESS_FI",
            "L:N_DISPLAY_BRIGHTNESS_ECAM_U", "L:N_DISPLAY_BRIGHTNESS_ECAM_L",
            "L:N_BRIGHTNESS_ANNUNCIATORS",
            "L:I_ECAM_ENGINE", "L:I_ECAM_ELEC", "L:I_ECAM_APU", "L:I_ECAM_DOOR",
            "L:I_ECAM_WHEEL", "L:I_ECAM_FUEL", "L:I_ECAM_HYD", "L:I_ECAM_FCTL",
            "L:I_ECAM_BLEED", "L:I_ECAM_CAB_PRESS", "L:I_ECAM_COND", "L:I_ECAM_STATUS", "L:I_ECAM_ALL",
            "L:S_ECAM_ALL", "L:S_ECAM_TO", "L:S_OH_SIGNS", "L:S_OH_SIGNS_SMOKING",
            "L:S_WR_SYS", "L:S_WR_MODE", "L:S_WR_PRED_WS", "L:S_WR_MULTISCAN", "L:S_WR_TEST",
            "L:S_WR_AUTO", "L:B_WR_AUTO", "L:S_WR_GCS",
            "L:A_WR_TILT", "L:N_WR_TILT", "L:B_WR_ON",
            # additive TCAS / XPDR (Fenix pedestal)
            "L:S_XPDR_MODE", "L:S_XPDR_OPERATION", "L:S_XPDR_ALTREPORTING",
            "L:S_TCAS_RANGE", "L:S_XPDR_ATC",
            "L:A32NX_SWITCH_TCAS_Position", "L:A32NX_TCAS_MODE", "L:A32NX_TCAS_TA_ONLY",
            "L:S_FCU_EFIS1_TERR", "L:I_FCU_EFIS1_TERR", "L:A_FCU_EFIS1_TERR",
            "L:S_FCU_EFIS1_TERRONND", "L:B_ND_TERR", "L:I_ND_TERR", "L:S_ND_TERR",
            "L:A32NX_EFIS_TERR_L_ACTIVE", "L:A32NX_EFIS_TERR_R_ACTIVE",
            "L:BTN_TERRONND_L_ACTIVE", "L:A32NX_EFIS_TERR_1_ACTIVE",
            "L:N_THR_LIMIT_EPR",
            "L:S_ECAM_ENGINE", "L:S_ECAM_BLEED", "L:S_ECAM_CAB_PRESS",
            "L:S_ECAM_ELEC", "L:S_ECAM_HYD", "L:S_ECAM_FUEL",
            "L:S_ECAM_APU", "L:S_ECAM_COND", "L:S_ECAM_DOOR",
            "L:S_ECAM_WHEEL", "L:S_ECAM_FCTL", "L:S_ECAM_STATUS",
            "L:S_DOOR_1_L", "L:S_DOOR_1_R", "L:S_DOOR_2_L", "L:S_DOOR_2_R",
            "L:S_DOOR_3_L", "L:S_DOOR_3_R", "L:S_DOOR_4_L", "L:S_DOOR_4_R",
            "L:S_DOOR_FWD_LEFT", "L:S_DOOR_FWD_RIGHT",
            "L:S_DOOR_AFT_LEFT", "L:S_DOOR_AFT_RIGHT",
            "L:A_DOOR_FWD_L", "L:A_DOOR_FWD_R",
            "L:S_FCU_EFIS1_CSTR", "L:S_FCU_EFIS1_WPT", "L:S_FCU_EFIS1_VORD",
            "L:S_FCU_EFIS1_NDB", "L:S_FCU_EFIS1_ARPT",
            "L:I_FCU_EFIS1_CSTR", "L:I_FCU_EFIS1_WPT", "L:I_FCU_EFIS1_VORD",
            "L:I_FCU_EFIS1_NDB", "L:I_FCU_EFIS1_ARPT",
            "L:S_FCU_EFIS1_NAV1", "L:S_FCU_EFIS1_NAV2",
            "L:N_EWD_TO_MEMO", "L:B_EWD_TO_MEMO", "L:B_EWD_LDG_MEMO", "L:N_EWD_LDG_MEMO",
            "L:B_TO_INHIBIT", "L:B_LDG_INHIBIT", "L:B_CABIN_READY",
            "L:S_OH_ANTIICE_ENG1", "L:S_OH_ANTIICE_ENG2", "L:S_OH_ANTIICE_WING",
            "L:S_OH_PNEUMATIC_PACK1", "L:S_OH_PNEUMATIC_PACK2",
            "L:S_MIP_PARKING_BRAKE",
            "L:I_OH_PNEUMATIC_PACK1_FAULT", "L:I_OH_PNEUMATIC_PACK2_FAULT",
            "L:I_MIP_MASTER_WARN_PB", "L:I_MIP_MASTER_CAUT_PB",
            # RMP / COM selection lamps (freqs come from AircraftRequests COM_*)
            "L:S_PED_RMP1_POWER", "L:S_PED_RMP2_POWER",
            "L:S_PED_RMP1_VHF1", "L:S_PED_RMP1_VHF2", "L:S_PED_RMP1_VHF3",
            "L:S_PED_RMP2_VHF1", "L:S_PED_RMP2_VHF2", "L:S_PED_RMP2_VHF3",
            "L:I_PED_RMP1_VHF1", "L:I_PED_RMP1_VHF2", "L:I_PED_RMP1_VHF3", "L:I_PED_RMP1_SEL",
            "L:I_PED_RMP2_VHF1", "L:I_PED_RMP2_VHF2", "L:I_PED_RMP2_VHF3", "L:I_PED_RMP2_SEL",
            "L:N_PED_RMP1_ACTIVE", "L:N_PED_RMP1_STDBY",
            "L:N_PED_RMP2_ACTIVE", "L:N_PED_RMP2_STDBY",
        ]
        # ACP / ASP + ASP2 (Fenix)
        for pref in ("ASP", "ASP2"):
            for ch in _ACP_TX:
                names.append(f"L:S_{pref}_{ch}_SEND")
                names.append(f"L:I_{pref}_{ch}_SEND")
                if ch != "PA":
                    names.append(f"L:I_{pref}_{ch}_CALL")
            for ch in _ACP_CHANS:
                names.append(f"L:S_{pref}_{ch}_REC_LATCH")
                names.append(f"L:A_{pref}_{ch}_VOLUME")
            for ind in set(_ACP_REC_IND.values()):
                names.append(f"L:I_{pref}_{ind}_REC")
            names += [
                f"L:S_{pref}_VOICE", f"L:I_{pref}_VOICE",
                f"L:S_{pref}_RESET", f"L:S_{pref}_INTRAD",
            ]
        out = {}
        t0 = int(time.time() * 1000)
        for i, n in enumerate(names):
            try:
                # High TTL on main-thread LVars — hot path must not block; EFIS comes from worker
                r = Request([n.encode(), b"Number"], sm, _time=500, _dec=n, _attemps=1)
                r.LastData = t0 - (i % 20) * 2
                out[n] = r
            except Exception:
                pass
        return out

    # Power-critical — refreshed every systems tick (must not go stale → false COLD)
    _POWER_LVARS = (
        "L:S_OH_ELEC_BAT1", "L:S_OH_ELEC_BAT2",
        "L:S_OH_ELEC_EXT_PWR",
        "L:I_OH_ELEC_EXT_PWR_L", "L:I_OH_ELEC_EXT_PWR_U",
        "L:I_OH_ELEC_EXT_PWR_ON", "L:I_OH_ELEC_EXT_PWR_AVAIL",
        "EXTERNAL POWER ON", "EXTERNAL POWER AVAILABLE",
        "L:S_OH_ELEC_APU_MASTER", "L:S_OH_ELEC_APU_GENERATOR",
        "L:I_OH_ELEC_APU_START_U", "L:A320_Sound:APU_N1", "L:N_APU_N",
        "L:I_DU_PFD_CPT", "L:B_EWD_ON",
        "L:N_BRIGHTNESS_ANNUNCIATORS", "L:N_DISPLAY_BRIGHTNESS_CO",
        "L:N_DISPLAY_BRIGHTNESS_CI", "L:N_DISPLAY_BRIGHTNESS_ECAM_U",
        "L:I_FCU_EFIS1_FD",
    )
    # EFIS must stay fresh — ND mode/zoom were stuck at 0 when None → 0 clobber happened
    _EFIS_LVARS = (
        "L:S_FCU_EFIS1_ND_MODE", "L:S_FCU_EFIS1_ND_ZOOM", "L:S_FCU_EFIS1_BARO_STD",
        "L:S_FCU_EFIS1_BARO_MODE", "L:N_FCU_EFIS1_BARO_STD",
        "L:N_FCU_EFIS1_BARO_HPA", "L:N_FCU_EFIS1_ND_ZOOM", "L:A_FCU_EFIS1_ND_MODE",
        "L:I_FCU_EFIS1_FD", "L:I_FCU_EFIS1_WXR", "L:I_ND_WXR", "L:S_FCU_EFIS1_LS",
        # additive WXR pedestal + TCAS (ND overlay / TA ONLY)
        "L:S_WR_SYS", "L:S_WR_MODE", "L:S_WR_AUTO", "L:B_WR_AUTO", "L:S_WR_TEST",
        "L:N_WR_TILT", "L:A_WR_TILT", "L:B_WR_ON",
        "L:S_FCU_EFIS1_TERR", "L:I_FCU_EFIS1_TERR", "L:B_ND_TERR", "L:I_ND_TERR",
        "L:A32NX_EFIS_TERR_L_ACTIVE", "L:A32NX_EFIS_TERR_R_ACTIVE",
        "L:BTN_TERRONND_L_ACTIVE", "L:A32NX_EFIS_TERR_1_ACTIVE",
        "L:S_XPDR_MODE", "L:S_XPDR_OPERATION", "L:S_XPDR_ALTREPORTING", "L:S_TCAS_RANGE",
        "L:A32NX_SWITCH_TCAS_Position", "L:A32NX_TCAS_MODE", "L:A32NX_TCAS_TA_ONLY",
    )
    # Tiny set refreshed often — attitude/speed come from AircraftRequests (fast)
    _FAST_LVARS = _POWER_LVARS + _EFIS_LVARS + (
        "L:N_FCU_SPEED", "L:N_FCU_HEADING", "L:N_FCU_ALTITUDE", "L:N_FCU_VERTICAL_SPEED",
        "L:I_FCU_AP1", "L:I_FCU_ATHR",
        "L:I_FCU_SPEED_MANAGED", "L:I_FCU_HEADING_MANAGED", "L:I_FCU_ALT_MANAGED",
        # IR ALIGN edge must be caught immediately for Fenix-matching EWD minutes
        "L:I_OH_NAV_IR1_ALIGN", "L:I_OH_NAV_IR2_ALIGN", "L:I_OH_NAV_IR3_ALIGN",
        "L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE",
        "L:B_ADIRS_IR1_ALIGNED", "L:B_ADIRS_IR2_ALIGNED", "L:B_ADIRS_IR3_ALIGNED",
        "L:B_ADIRS_ALIGNED",
        "L:N_ADIRS_REMAINING_IR_ALIGNMENT_TIME", "L:N_ADIRS_ALIGN_TIME",
        "L:N_OH_NAV_IR_ALIGN_TIME", "L:N_OH_NAV_IR1_ALIGN_TIME",
    )

    def _refresh_lv_cache(self, lvars, names=None):
        """Pull SimConnect LVar values into a local cache (one round per name)."""
        if not hasattr(self, "_lv_cache"):
            self._lv_cache = {}
        if not lvars:
            return
        for name in (names or lvars.keys()):
            r = lvars.get(name)
            if not r:
                continue
            try:
                v = r.value
                # Fenix LVars often return None between ticks — NEVER clobber last-good with 0
                if v is None:
                    continue
                self._lv_cache[name] = float(v)
            except Exception:
                pass

    def _navaid_mode(self, side, lvars=None):
        """Fenix ND navaidMode: 0=OFF, 1=ADF, 2=VOR.
        Prefer A32NX_EFIS_L_NAVAID_n_MODE; else map S_FCU_EFIS1_NAVn (0=VOR,1=OFF,2=ADF)."""
        cache = getattr(self, "_lv_cache", {}) or {}
        side = 1 if int(side) != 2 else 2
        for n in (
            f"L:A32NX_EFIS_L_NAVAID_{side}_MODE",
            f"L:A32NX_EFIS_R_NAVAID_{side}_MODE",
            f"L:A32NX_EFIS_1_NAVAID_{side}_MODE",
        ):
            v = cache.get(n)
            if v is None and lvars is not None:
                v = self._lv(lvars, n)
            if v is not None:
                try:
                    return max(0, min(2, int(round(float(v)))))
                except Exception:
                    pass
        s_name = f"L:S_FCU_EFIS1_NAV{side}"
        s = cache.get(s_name)
        if s is None and lvars is not None:
            s = self._lv(lvars, s_name)
        try:
            s = int(round(float(s if s is not None else 1)))
        except Exception:
            s = 1
        # Physical EFIS: 0=VOR, 1=OFF, 2=ADF → ND enum 2/0/1
        if s == 0:
            return 2
        if s == 2:
            return 1
        return 0

    def _captain_ls(self) -> bool:
        """Captain LS follows the lit EFIS lamp. The click counter must not invert it."""
        cache = getattr(self, "_lv_cache", {}) or {}
        lamp = cache.get("L:I_FCU_EFIS1_LS")
        if lamp is not None:
            try:
                return float(lamp) > 0.5
            except (TypeError, ValueError):
                pass
        return bool(getattr(self, "_ls_latched", False))

    def _pick_fcu_vs(self, primary, extra=None, mode=None) -> float:
        """Fenix selected vertical speed. N_FCU_VS wins when the long name stays 0."""
        best = 0.0
        for raw in (extra, primary):
            try:
                v = float(raw or 0)
            except (TypeError, ValueError):
                continue
            if abs(v) > abs(best):
                best = v
        try:
            mv = float(mode or 0)
        except (TypeError, ValueError):
            mv = 0.0
        if abs(mv) > 60.0 and abs(mv) > abs(best):
            best = mv
        if 0.5 < abs(best) <= 60.0:
            best *= 100.0
        return best

    def _press_latch(self, slot: str, counter: str, lamp: str, start_on: bool = False) -> bool:
        """Fenix pushbutton. The I_ lamp wins once it has been seen on. Otherwise each S_ click flips."""
        cache = getattr(self, "_lv_cache", {}) or {}
        state = getattr(self, slot, None)
        if not isinstance(state, dict):
            state = {"s": None, "on": bool(start_on), "i_seen": False}
            setattr(self, slot, state)
        lamp_v = cache.get(lamp)
        if lamp_v is not None:
            try:
                lit = float(lamp_v) > 0.5
            except (TypeError, ValueError):
                lit = False
            if lit:
                state["i_seen"] = True
                state["on"] = True
            elif state["i_seen"]:
                state["on"] = False
        raw = cache.get(counter)
        if raw is not None and not state["i_seen"]:
            try:
                cur = float(raw)
            except (TypeError, ValueError):
                cur = None
            if cur is not None:
                prev = state.get("s")
                if prev is not None and cur > float(prev) + 0.25:
                    state["on"] = not state["on"]
                state["s"] = cur
        return bool(state["on"])

    def _compute_terr_on_nd(self, lvars=None):
        """TERR ON ND follows the Fenix lamp. The S_ value is a click counter and stays high when TERR is off."""
        cache = getattr(self, "_lv_cache", {}) or {}
        lamps = (
            "L:I_MIP_GPWS_TERRAIN_ON_ND_CAPT",
            "L:B_MIP_GPWS_TERRAIN_ON_ND_CAPT",
            "L:I_FCU_EFIS1_TERR",
            "L:A_FCU_EFIS1_TERR",
            "L:I_ND_TERR",
            "L:B_ND_TERR",
            "L:A32NX_EFIS_TERR_L_ACTIVE",
            "L:A32NX_EFIS_TERR_R_ACTIVE",
            "L:A32NX_EFIS_TERR_1_ACTIVE",
            "L:BTN_TERRONND_L_ACTIVE",
        )
        for name in lamps:
            raw = cache.get(name)
            if raw is None:
                continue
            try:
                if float(raw) > 0.5:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _compute_ta_only(self, lvars, data=None):
        """Fenix ND TA ONLY: XPDR TA, or TA/RA with RA inhibit (<1000 ft / on ground)."""
        data = data or {}
        cache = getattr(self, "_lv_cache", {}) or {}
        ta_flag = cache.get("L:A32NX_TCAS_TA_ONLY")
        if ta_flag is not None and float(ta_flag) > 0.5:
            return True
        # Prefer Fenix pedestal S_XPDR_MODE (A32NX_SWITCH often stays 0 unused)
        if "L:S_XPDR_MODE" in cache and cache["L:S_XPDR_MODE"] is not None:
            mode = int(round(float(cache["L:S_XPDR_MODE"])))
        elif data.get("xpdrMode") is not None:
            mode = int(round(float(data.get("xpdrMode") or 0)))
        elif "L:A32NX_SWITCH_TCAS_Position" in cache and cache["L:A32NX_SWITCH_TCAS_Position"] is not None:
            mode = int(round(float(cache["L:A32NX_SWITCH_TCAS_Position"])))
        else:
            mode = int(round(float(self._lv(lvars, "L:S_XPDR_MODE") if lvars else 0)))
        # 0=STBY → no TA ONLY; 1=TA → always; 2=TA/RA → TA ONLY when RA inhibited
        if mode == 1:
            return True
        if mode != 2:
            return False
        ra = data.get("radioAlt")
        if ra is None:
            ra = cache.get("RADIO_HEIGHT")
        try:
            ra = float(ra) if ra is not None else 9999.0
        except Exception:
            ra = 9999.0
        on_gnd = bool(data.get("onGround") or data.get("simOnGround"))
        return on_gnd or ra < 1000.0

    def _du_bright(self, knob: str, emissive: str):
        """Knob position when the pilot has moved it, otherwise the Fenix emissive."""
        cache = getattr(self, "_lv_cache", {}) or {}

        def _norm(name: str):
            if name not in cache or cache[name] is None:
                return None
            try:
                v = float(cache[name])
            except (TypeError, ValueError):
                return None
            if v > 1.5:
                v = v / 100.0
            return max(0.0, min(1.0, v))

        turned = _norm(knob)
        lit = _norm(emissive)
        if not hasattr(self, "_bright_seen"):
            self._bright_seen = set()
        # A knob that was never moved often sits at 0 and would paint the DU black.
        if lit is not None and lit > 0.02:
            self._bright_seen.add(knob)
            return lit
        if turned is not None and turned > 0.02:
            self._bright_seen.add(knob)
            return turned
        if knob in self._bright_seen and turned is not None:
            return turned
        return None

    def _lv(self, lvars, name, default=0.0):
        # Cache-only in hot path — never call Request.value here (blocks 50–200ms)
        cache = getattr(self, "_lv_cache", None)
        if cache is not None and name in cache:
            return cache[name]
        return default

    def _flag_in(self, src, name):
        if not isinstance(src, dict) or name not in src or src.get(name) is None:
            return False, False
        try:
            return True, float(src.get(name) or 0) > 0.5
        except (TypeError, ValueError):
            return True, False

    def _msfs_flag(self, *names) -> bool:
        """True when any cached SimVar name is on. GPU is stored under both spellings."""
        aqp = getattr(self, "_aq_cache", None) or {}
        lv = getattr(self, "_lv_cache", None) or {}
        for name in names:
            for src in (aqp, lv):
                known, val = self._flag_in(src, name)
                if known and val:
                    return True
        return False

    def _ext_button_on(self) -> bool:
        """Blue EXT ON. Green AVAIL alone stays dark.

        The ON-lamp LVar is often 0 while the overhead button is in.
        The GPU itself arrives as EXTERNAL_POWER_ON. AVAIL out plus that
        GPU is the blue ON state.
        """
        aqp = getattr(self, "_aq_cache", None) or {}
        lv = getattr(self, "_lv_cache", None) or {}

        def pick(name):
            known, val = self._flag_in(aqp, name)
            if known:
                return True, val
            return self._flag_in(lv, name)

        _lk, ext_l = pick("L:I_OH_ELEC_EXT_PWR_L")
        _ok, ext_on_alt = pick("L:I_OH_ELEC_EXT_PWR_ON")
        u_known, ext_u = pick("L:I_OH_ELEC_EXT_PWR_U")
        sw = False
        for src in (aqp, lv):
            if "L:S_OH_ELEC_EXT_PWR" in src and src.get("L:S_OH_ELEC_EXT_PWR") is not None:
                try:
                    raw = float(src.get("L:S_OH_ELEC_EXT_PWR") or 0)
                    sw = 0.5 < raw < 1.5
                except (TypeError, ValueError):
                    sw = False
                break
        gpu = self._msfs_flag("EXTERNAL_POWER_ON", "EXTERNAL POWER ON")
        # Green AVAIL (upper lamp) stays dark. GPU on with that lamp out, or with
        # the lamp missing, is the blue ON state. The ON-lamp LVar often never arrives.
        gpu_btn = bool(gpu and not (u_known and ext_u))
        return bool(ext_l or ext_on_alt or sw or gpu_btn)

    _FENIX_DH_KEYS = (
        "L:A32NX_FM1_DECISION_HEIGHT", "L:A32NX_FM2_DECISION_HEIGHT",
        "L:A32NX_DMC_DH_LEFT", "L:A32NX_DMC_DH_RIGHT",
        "L:N_FCU_DH", "L:N_MIP_DH", "L:S_FCU_DH",
    )

    def _fenix_dh_known(self) -> bool:
        cache = getattr(self, "_lv_cache", None) or {}
        return any(name in cache for name in self._FENIX_DH_KEYS)

    def _fenix_dh(self, lvars, aq) -> float:
        """Fenix 0 means no RADIO minimum. The sim DH of 200 must not fill that in."""
        if self._fenix_dh_known():
            return self._first_positive_lv(lvars, self._FENIX_DH_KEYS, fallback=-1.0)
        try:
            fb = float(self._get(aq, "DECISION_HEIGHT") or -1)
        except Exception:
            fb = -1.0
        return self._first_positive_lv(lvars, self._FENIX_DH_KEYS, fallback=fb)

    def _first_positive_lv(self, lvars, names, fallback=-1.0):
        """Return first LVar > 0 (set minimums); else fallback if > 0 else -1."""
        cache = getattr(self, "_lv_cache", None) or {}
        for name in names:
            if name in cache:
                try:
                    v = float(cache[name])
                    if v > 0:
                        return v
                except Exception:
                    pass
            else:
                try:
                    v = float(self._lv(lvars, name, -1.0))
                    if v > 0:
                        return v
                except Exception:
                    pass
        try:
            fb = float(fallback)
            return fb if fb > 0 else -1.0
        except Exception:
            return -1.0

    def _get(self, aq, name, default=0.0):
        try:
            v = aq.get(name)
            if v is None:
                return default
            return float(v)
        except Exception:
            return default

    def _radio_alt_ft(self, aq, on_ground=None):
        """Fenix RA is 0 on the ground. Do not replace a real 0 with gear-height AGL."""
        try:
            raw = aq.get("RADIO_HEIGHT") if aq is not None else None
        except Exception:
            raw = None
        if raw is None:
            ra = max(0.0, self._get(aq, "PLANE_ALT_ABOVE_GROUND"))
        else:
            try:
                ra = max(0.0, float(raw))
            except Exception:
                ra = 0.0
        if on_ground is None and aq is not None:
            on_ground = self._get(aq, "SIM_ON_GROUND") > 0.5
        # Gear-height ~10 ft is not the Fenix RA. On the ground the digits are 0.
        if on_ground and ra < 25.0:
            return 0.0
        return ra

    def _get_str(self, aq, name, default=""):
        try:
            v = aq.get(name)
            if v is None:
                return default
            if isinstance(v, (bytes, bytearray)):
                return v.decode("utf-8", errors="ignore").strip("\x00").strip()
            return str(v).strip("\x00").strip()
        except Exception:
            return default

    def _rad2deg(self, v: float) -> float:
        return float(v) * (180.0 / math.pi)

    def _gs_knots(self, gs_raw, ias=0.0) -> float:
        """MSFS GROUND VELOCITY is m/s — convert to kt unless wrapper already did."""
        gs = float(gs_raw or 0.0)
        ias = float(ias or 0.0)
        if gs <= 0:
            return 0.0
        gs_kt = gs * 1.94384449244
        # Already knots if close to IAS in flight, or implausibly fast as m/s
        if gs > 250:
            return gs
        if ias > 60 and abs(gs - ias) < abs(gs_kt - ias) * 0.85:
            return gs
        # Parked / taxi: raw m/s is typically < ~25; accept conversion
        return gs_kt

    def _pct(self, v: float) -> float:
        v = float(v or 0)
        return v * 100.0 if abs(v) <= 1.5 else v

    def _indicated_pct(self, sound, sim) -> float:
        """Fenix E/WD N1 is the sound LVar, including 0 when the engine is off.
        The turbine SimVar keeps a residual spool and is only a fallback."""
        if sound is not None:
            snd = self._pct(sound)
            if 0.0 <= snd <= 130.0:
                return snd
        try:
            sm = float(sim or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if 0.0 < sm <= 1.5:
            sm *= 100.0
        return sm

    def _n2_indicated(self, sound, sim) -> float:
        """N2 on the glass. A near-zero Fenix value means the engine is stopped."""
        if sound is not None:
            snd = self._pct(sound)
            if 0.0 <= snd <= 130.0:
                return snd
        try:
            sm = float(sim or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if 0.0 < sm <= 1.5:
            sm *= 100.0
        return sm

    def _egt_c(self, raw: float, n1: float, sat_c: float) -> float:
        v = float(raw or 0)
        if v <= 0:
            return max(0.0, sat_c)
        if 400 <= v <= 2500:
            c = (v - 491.67) * 5.0 / 9.0
            if n1 < 1.0:
                return max(0.0, min(c, sat_c + 30.0))
            return max(0.0, c)
        # Fenix sound EGT sometimes already °C or 0..1
        if v <= 1.5 and n1 > 5:
            return max(sat_c, v * 900.0)
        if n1 < 1.0:
            return max(0.0, sat_c)
        return v

    def _read(self, aq, lvars=None) -> dict:
        sat_raw = self._get(aq, "AMBIENT_TEMPERATURE")
        # MSFS may publish °C or Rankine; Rankine is typically > 400
        if sat_raw > 200:
            sat_c = (sat_raw - 491.67) * 5.0 / 9.0
        else:
            sat_c = sat_raw
        tat_raw = self._get(aq, "TOTAL_AIR_TEMPERATURE")
        if tat_raw > 200:
            tat_c = (tat_raw - 491.67) * 5.0 / 9.0
        elif tat_raw != 0 or sat_c != 0:
            tat_c = tat_raw if abs(tat_raw) > 0.01 else sat_c
        else:
            tat_c = sat_c
        # additive: Fenix probe temps override MSFS ambient when present (°C)
        def _fenix_temp_c(names):
            for _n in names:
                if lvars is None:
                    break
                _v = self._lv(lvars, _n, default=None)
                if _v is None:
                    continue
                _v = float(_v)
                if _v > 200:  # Kelvin
                    _v = _v - 273.15
                if -90.0 <= _v <= 90.0:
                    return _v
            return None
        _fx_sat = _fenix_temp_c(("L:N_SAT", "L:N_ADIRS_SAT", "L:N_EWD_SAT", "L:N_ISA_SAT"))
        _fx_tat = _fenix_temp_c(("L:N_TAT", "L:N_ADIRS_TAT", "L:N_EWD_TAT", "L:N_ISA_TAT"))
        if _fx_sat is not None:
            sat_c = _fx_sat
        if _fx_tat is not None:
            tat_c = _fx_tat
        elif _fx_sat is not None:
            tat_c = _fx_sat
        # --- engines: prefer Fenix sound LVars (percent over 100), fallback SimVars ---
        n1_1 = self._indicated_pct(self._lv(lvars, "L:A320_Sound:ENG_1_N1"), self._get(aq, "TURB_ENG_N1:1"))
        n1_2 = self._indicated_pct(self._lv(lvars, "L:A320_Sound:ENG_2_N1"), self._get(aq, "TURB_ENG_N1:2"))
        n2_1 = self._n2_indicated(self._lv(lvars, "L:A320_Sound:ENG_1_N2"), self._get(aq, "TURB_ENG_N2:1"))
        n2_2 = self._n2_indicated(self._lv(lvars, "L:A320_Sound:ENG_2_N2"), self._get(aq, "TURB_ENG_N2:2"))
        egt_raw_1 = self._get(aq, "TURB_ENG_EGT:1") or self._get(aq, "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:1")
        egt_raw_2 = self._get(aq, "TURB_ENG_EGT:2") or self._get(aq, "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:2")
        egt_1 = self._egt_c(egt_raw_1, n1_1, sat_c)
        egt_2 = self._egt_c(egt_raw_2, n1_2, sat_c)
        if self._lv(lvars, "L:A320_Sound:ENG_1_EGT") > 0:
            egt_1 = max(egt_1, self._egt_c(self._lv(lvars, "L:A320_Sound:ENG_1_EGT"), n1_1, sat_c))
        if self._lv(lvars, "L:A320_Sound:ENG_2_EGT") > 0:
            egt_2 = max(egt_2, self._egt_c(self._lv(lvars, "L:A320_Sound:ENG_2_EGT"), n1_2, sat_c))
        ff1 = gph_to_kgh(self._get(aq, "ENG_FUEL_FLOW_GPH:1")) if n1_1 > 15 else 0.0
        ff2 = gph_to_kgh(self._get(aq, "ENG_FUEL_FLOW_GPH:2")) if n1_2 > 15 else 0.0

        # --- Fenix overhead (Cockpit_Behavior.xml names) ---
        bat1 = self._lv(lvars, "L:S_OH_ELEC_BAT1") > 0.5
        bat2 = self._lv(lvars, "L:S_OH_ELEC_BAT2") > 0.5
        # EXT PWR: Fenix lights + MSFS GPU. S_* only counts as 0/1 (Fenix can return garbage e.g. 22).
        _ext_s = self._lv(lvars, "L:S_OH_ELEC_EXT_PWR")
        ext_sw = (0.5 < _ext_s < 1.5)
        # Fenix/Airbus pb: upper half = AVAIL (I_*_U), lower half = ON (I_*_L)
        ext_u = self._lv(lvars, "L:I_OH_ELEC_EXT_PWR_U") > 0.5  # AVAIL lamp
        ext_l = self._lv(lvars, "L:I_OH_ELEC_EXT_PWR_L") > 0.5  # ON lamp
        ext_on_alt = self._lv(lvars, "L:I_OH_ELEC_EXT_PWR_ON") > 0.5
        ext_avail_alt = self._lv(lvars, "L:I_OH_ELEC_EXT_PWR_AVAIL") > 0.5
        # MSFS world GPU via dedicated Requests (not in AircraftRequests)
        msfs_ext_on = self._lv(lvars, "EXTERNAL POWER ON") > 0.5 or self._msfs_flag(
            "EXTERNAL_POWER_ON", "EXTERNAL POWER ON"
        )
        msfs_ext_avail = self._lv(lvars, "EXTERNAL POWER AVAILABLE") > 0.5 or self._msfs_flag(
            "EXTERNAL_POWER_AVAILABLE", "EXTERNAL POWER AVAILABLE"
        )
        fenix_on = bool(ext_sw or ext_l or ext_on_alt)          # lower/ON
        fenix_avail = bool((ext_u or ext_avail_alt) and not fenix_on)  # upper/AVAIL
        # Tentative — finalized after volts / DU flags (below)
        ext_on_raw = bool(fenix_on)
        ext_avail = bool((fenix_avail or msfs_ext_avail) and not ext_on_raw)
        ext_on = ext_on_raw
        if not hasattr(self, "_sticky_ext_on"):
            self._sticky_ext_on = False
            self._sticky_ac_live = False
        apu_master = self._lv(lvars, "L:S_OH_ELEC_APU_MASTER") > 0.5
        apu_start_sw = self._lv(lvars, "L:S_OH_ELEC_APU_START") > 0.5
        apu_gen_sw = self._lv(lvars, "L:S_OH_ELEC_APU_GENERATOR") > 0.5
        apu_avail_lt = self._lv(lvars, "L:I_OH_ELEC_APU_START_U") > 0.5
        apu_bleed = self._lv(lvars, "L:S_OH_PNEUMATIC_APU_BLEED") > 0.5
        gen1_sw = self._lv(lvars, "L:S_OH_ELEC_GEN1") > 0.5
        gen2_sw = self._lv(lvars, "L:S_OH_ELEC_GEN2") > 0.5
        eng1_master = self._lv(lvars, "L:S_ENG_MASTER_1") > 0.5
        eng2_master = self._lv(lvars, "L:S_ENG_MASTER_2") > 0.5
        # Fenix DU brightness (real names from Cockpit_Behavior.xml)
        pfd_bright = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_CO")
        nd_bright = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_CI")
        ecam_bright_u = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_ECAM_U")
        ecam_bright_l = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_ECAM_L")
        annun_bright = self._lv(lvars, "L:N_BRIGHTNESS_ANNUNCIATORS")
        fcu_lit = (
            self._lv(lvars, "L:I_FCU_EFIS1_FD") > 0.5
            or self._lv(lvars, "L:I_FCU_AP1") > 0.5
            or self._lv(lvars, "L:I_FCU_AP2") > 0.5
            or self._lv(lvars, "L:I_FCU_ATHR") > 0.5
            or self._lv(lvars, "L:I_FCU_LOC") > 0.5
            or self._lv(lvars, "L:I_FCU_APPR") > 0.5
        )
        adirs1 = self._lv(lvars, "L:S_OH_NAV_IR1_MODE")
        adirs2 = self._lv(lvars, "L:S_OH_NAV_IR2_MODE")
        adirs3 = self._lv(lvars, "L:S_OH_NAV_IR3_MODE")
        ir1_aligning = self._lv(lvars, "L:I_OH_NAV_IR1_ALIGN") > 0.5
        ir2_aligning = self._lv(lvars, "L:I_OH_NAV_IR2_ALIGN") > 0.5
        ir3_aligning = self._lv(lvars, "L:I_OH_NAV_IR3_ALIGN") > 0.5
        # B_* when SimConnect publishes them; EFB Ready / Instant ADIRS often leave B_*=0
        b_ir1 = self._lv(lvars, "L:B_ADIRS_IR1_ALIGNED") > 0.5
        b_ir2 = self._lv(lvars, "L:B_ADIRS_IR2_ALIGNED") > 0.5
        b_ir3 = self._lv(lvars, "L:B_ADIRS_IR3_ALIGNED") > 0.5
        b_any = (self._lv(lvars, "L:B_ADIRS_ALIGNED") > 0.5) or b_ir1 or b_ir2 or b_ir3
        panel_irs = _panel_state_is_irs_ready(get_fenix_panel_state())
        any_ir_aligning_early = ir1_aligning or ir2_aligning or ir3_aligning
        # Ready/TurnAround + IR NAV + ALIGN lamps off → treat aligned (Fenix panel states)
        soft_aligned = bool(
            panel_irs
            and (adirs1 >= 0.5 or adirs2 >= 0.5 or adirs3 >= 0.5)
            and not any_ir_aligning_early
        )
        ir1_aligned = (b_ir1 or soft_aligned) and not ir1_aligning and adirs1 >= 0.5
        ir2_aligned = (b_ir2 or soft_aligned) and not ir2_aligning and adirs2 >= 0.5
        ir3_aligned = (b_ir3 or soft_aligned) and not ir3_aligning and adirs3 >= 0.5
        adirs_aligned = bool((b_any or soft_aligned) and not any_ir_aligning_early)
        if any_ir_aligning_early:
            adirs_aligned = False
            ir1_aligned = ir2_aligned = ir3_aligned = False

        apu_n = max(
            self._pct(self._get(aq, "APU_PCT_RPM")),
            self._pct(self._lv(lvars, "L:N_APU_N")),
            self._pct(self._lv(lvars, "L:A320_Sound:APU_N1")),
        )
        apu_egt = self._lv(lvars, "L:N_APU_EGT") or self._lv(lvars, "L:A320_Sound:APU_EGT")
        if apu_egt <= 1.5 and apu_n > 5:
            apu_egt = 200 + apu_n * 2.0
        apu_gen = apu_gen_sw and (apu_n >= 95 or apu_avail_lt or self._get(aq, "APU_GENERATOR_ACTIVE") > 0.5)
        # Fenix/MSFS often report ~12% N1 windmill residual on shutdown — require near-idle
        gen1 = gen1_sw and n1_1 > 18 and eng1_master
        gen2 = gen2_sw and n1_2 > 18 and eng2_master

        # Authoritative Fenix bus volts (not MSFS ELECTRICAL_* which lie on Fenix)
        bat1_v = self._lv(lvars, "L:N_ELEC_VOLT_BAT_1")
        bat2_v = self._lv(lvars, "L:N_ELEC_VOLT_BAT_2")
        ac1_v = max(self._lv(lvars, "L:N_ELEC_VOLT_AC_1"), self._lv(lvars, "L:N_OH_ELEC_AC1_V"))
        ac2_v = self._lv(lvars, "L:N_ELEC_VOLT_AC_2")
        ac_ess_v = self._lv(lvars, "L:N_ELEC_VOLT_AC_ESS")
        dc_ess_v = self._lv(lvars, "L:N_ELEC_VOLT_DC_ESS")
        dc_bat_v = self._lv(lvars, "L:N_ELEC_VOLT_DC_BAT")
        bus_on = (
            self._lv(lvars, "L:E_ELEC_AC_1") > 0.5
            or self._lv(lvars, "L:E_ELEC_AC_ESS") > 0.5
            or self._lv(lvars, "L:E_OH_ELEC_AC1") > 0.5
            or ac1_v > 50 or ac2_v > 50 or ac_ess_v > 50
            or dc_ess_v > 20 or dc_bat_v > 20
        )
        # Fenix DU lit: real DU flags — NOT annun alone (BAT keeps annun=1 when cold)
        fenix_du_lit = bool(
            self._lv(lvars, "L:I_DU_PFD_CPT") > 0.5
            or self._lv(lvars, "L:B_EWD_ON") > 0.5
        )
        # Finalize EXT: ON = lower lamp (L) / clean S / ON-alt. Upper (U)=AVAIL never powers.
        ext_sw_clean = bool(0.5 < _ext_s < 1.5)
        fenix_on_lamp = bool(ext_l or ext_on_alt)
        avail_only = bool((ext_u or ext_avail_alt or msfs_ext_avail) and not fenix_on_lamp and not ext_sw_clean)
        # Cockpit truth is the ON lamp. MSFS EXTERNAL POWER ON stays 1 while the
        # overhead button is only AVAIL (upper lamp). That must not keep the DUs lit.
        fenix_on_evidenced = bool(ext_sw_clean or ext_on_alt or ext_l or self._ext_button_on())
        if ext_l or ext_on_alt or ext_sw_clean or fenix_on_evidenced:
            avail_only = False
        if avail_only or not fenix_on_evidenced:
            ext_on_raw = False
        else:
            ext_on_raw = True
        ext_avail = bool((fenix_avail or msfs_ext_avail) and not ext_on_raw)
        # Brightness pots: Fenix LVars often stay 0 via SimConnect — treat all-zero as unknown/ON
        pot_up = (pfd_bright > 0.05 or ecam_bright_u > 0.05 or nd_bright > 0.05 or annun_bright > 0.05)
        if pfd_bright == 0 and ecam_bright_u == 0 and nd_bright == 0 and annun_bright == 0:
            pot_up = True
        fenix_du_on = bool(
            fenix_du_lit
            or (ext_on_raw and pot_up)
        )
        # Bus: volts/DU, OR confirmed Fenix EXT ON (ON lamp / MSFS GPU).
        # BAT LVars often stay 0 via SimConnect while EXT is already feeding — do not require BAT.
        bus_live = bool(
            ac1_v > 90 or ac2_v > 90 or ac_ess_v > 90
            or fenix_du_lit
            or (ext_on_raw and (bat1 or bat2 or msfs_ext_on or fenix_on_lamp))
        )
        if not hasattr(self, "_ext_feed_hi"):
            self._ext_feed_hi = 0
        if ext_on_raw and bus_live:
            # Instant feed on confirmed ON (no multi-frame lag before self-test)
            self._ext_feed_hi = 2
            self._sticky_ext_on = True
        else:
            # EXT OFF / AVAIL-only → drop immediately (no sticky ghost power)
            self._ext_feed_hi = 0
            self._sticky_ext_on = False
        ext_feeding = bool(ext_on_raw and bus_live)
        # Follow Fenix DUs only when they are actually lit (not invent from EXT)
        fenix_ac_live = bool(fenix_du_lit)
        # additive: Fenix EXT ON pb/lamp = powered (WELCOME/self-test only when EXT truly OFF)
        has_ac_source = bool(
            ext_feeding or ext_on_raw or apu_gen or gen1 or gen2 or fenix_ac_live
        )
        if has_ac_source and bus_live:
            self._sticky_ac_live = True
        if not has_ac_source:
            self._sticky_ac_live = False
            self._sticky_ext_on = False
            self._ext_feed_hi = 0
        ext_on = bool(ext_feeding or (ext_on_raw and msfs_ext_on))
        du_powered = bool(
            has_ac_source
            and (bus_live or self._sticky_ac_live or ext_on_raw or apu_gen or gen1 or gen2 or fenix_ac_live)
        )
        ac_live = du_powered
        cold_dark = not has_ac_source
        if cold_dark:
            ac_live = False
            fenix_du_on = False
            self._sticky_ac_live = False
            self._sticky_ext_on = False
            self._ext_feed_hi = 0
            ext_on = False
            du_powered = False
        elif ext_on_raw:
            # EXT ON → never cold & dark (even if volts/DU flags lag)
            cold_dark = False
            ac_live = True
            du_powered = True
            fenix_du_on = True
            if not ext_on:
                ext_on = True

        # FOB kg — SimConnect FUEL TOTAL QUANTITY WEIGHT is pounds (lb/gal≈6.7).
        # Old heuristic (only convert if >25000) left A320 loads as "fake kg" (e.g. 6614 lb → shown 6614).
        fob_gal = float(self._get(aq, "FUEL_TOTAL_QUANTITY") or 0)
        fob_lb = float(self._get(aq, "FUEL_TOTAL_QUANTITY_WEIGHT") or 0)
        if fob_gal > 1.0:
            fob = fob_gal * 3.039  # Jet-A ≈ kg/US-gal
        elif fob_lb > 0:
            fob = fob_lb * 0.453592
        else:
            fob = 0.0
        # additive: Fenix FOB LVar (kg) when present and plausible
        for _fn in ("L:N_FOB", "L:N_EWD_FOB", "L:N_EWD_FOB_KG", "L:N_FOB_KG"):
            _fv = self._lv(lvars, _fn)
            if 200.0 < _fv < 25000.0:
                # reject values that look like unconverted pounds matching AQ lb
                if fob_lb > 100 and abs(_fv - fob_lb) < 2.0:
                    continue
                fob = _fv
                break

        hdg = self._rad2deg(self._get(aq, "PLANE_HEADING_DEGREES_MAGNETIC")) % 360
        track = self._rad2deg(self._get(aq, "GPS_GROUND_MAGNETIC_TRACK")) % 360
        pitch = -self._rad2deg(self._get(aq, "PLANE_PITCH_DEGREES"))
        bank = self._rad2deg(self._get(aq, "PLANE_BANK_DEGREES"))
        on_ground = self._get(aq, "SIM_ON_GROUND") > 0.5
        ias = self._get(aq, "AIRSPEED_INDICATED")
        tas = self._get(aq, "AIRSPEED_TRUE")
        gs = self._gs_knots(self._get(aq, "GROUND_VELOCITY"), ias)
        if gs < 1.0:
            track = hdg
        alt = self._get(aq, "INDICATED_ALTITUDE")
        vs = self._get(aq, "VERTICAL_SPEED")
        # VS sometimes m/s
        if abs(vs) < 30 and abs(self._get(aq, "VELOCITY_WORLD_Y")) > 0.5:
            vs = self._get(aq, "VELOCITY_WORLD_Y") * 196.85
        mach = self._get(aq, "AIRSPEED_MACH")
        if mach <= 0 and tas > 0:
            mach = tas / 661.47
        radio_alt = self._radio_alt_ft(aq)
        # AircraftRequests RADIO_HEIGHT is feet; leave as-is
        # Prefer Fenix EFIS baro HPA LVar (tracks knob immediately)
        qnh_lv = self._lv(lvars, "L:N_FCU_EFIS1_BARO_HPA")
        qnh = self._get(aq, "KOHLSMAN_SETTING_MB")
        if 800.0 <= qnh_lv <= 1100.0:
            qnh = qnh_lv
        elif qnh > 2000:  # Pa or 0.01 hPa scaled
            qnh = qnh / 100.0
        if qnh < 800 or qnh > 1100:
            qnh = 1013.25
        accel_z = self._get(aq, "ACCELERATION_BODY_Z")  # ft/s² forward-ish
        # Fenix FCU window values
        fcu_spd = self._lv(lvars, "L:N_FCU_SPEED")
        fcu_hdg = self._lv(lvars, "L:N_FCU_HEADING")
        fcu_alt_raw = self._lv(lvars, "L:N_FCU_ALTITUDE")
        fcu_vs = self._pick_fcu_vs(
            self._lv(lvars, "L:N_FCU_VERTICAL_SPEED"),
            self._lv(lvars, "L:N_FCU_VS"),
            self._lv(lvars, "L:S_FCU_VERTICAL_SPEED"),
        )
        # FCU alt display is FL-style (100 → 10000 ft) when ≤ 450
        fcu_alt = fcu_alt_raw * 100.0 if 0 < fcu_alt_raw <= 450 else fcu_alt_raw
        if not hasattr(self, "_last_nd_mode"):
            self._last_nd_mode = 3
            self._last_nd_zoom = 2
        cache = getattr(self, "_lv_cache", {})
        if "L:S_FCU_EFIS1_ND_MODE" in cache and cache["L:S_FCU_EFIS1_ND_MODE"] is not None:
            self._last_nd_mode = int(round(cache["L:S_FCU_EFIS1_ND_MODE"]))
        elif "L:A_FCU_EFIS1_ND_MODE" in cache and cache["L:A_FCU_EFIS1_ND_MODE"] is not None:
            am = float(cache["L:A_FCU_EFIS1_ND_MODE"])
            if 0 <= am <= 4.5:
                self._last_nd_mode = int(round(am))
        if "L:S_FCU_EFIS1_ND_ZOOM" in cache and cache["L:S_FCU_EFIS1_ND_ZOOM"] is not None:
            self._last_nd_zoom = int(round(cache["L:S_FCU_EFIS1_ND_ZOOM"]))
        elif "L:N_FCU_EFIS1_ND_ZOOM" in cache and cache["L:N_FCU_EFIS1_ND_ZOOM"] is not None:
            self._last_nd_zoom = int(round(cache["L:N_FCU_EFIS1_ND_ZOOM"]))
        nd_mode = self._last_nd_mode
        nd_zoom = self._last_nd_zoom
        nd_ranges = (10, 20, 40, 80, 160, 320)
        nd_range = nd_ranges[nd_zoom] if 0 <= nd_zoom < len(nd_ranges) else 40
        std_n = cache.get("L:N_FCU_EFIS1_BARO_STD")
        if std_n is not None:
            baro_std = float(std_n) > 0.5
        else:
            baro_std = False
        fd_on = self._lv(lvars, "L:I_FCU_EFIS1_FD") > 0.5
        ap1 = self._lv(lvars, "L:I_FCU_AP1") > 0.5
        ap2 = self._lv(lvars, "L:I_FCU_AP2") > 0.5
        athr = self._lv(lvars, "L:I_FCU_ATHR") > 0.5
        spd_managed = self._lv(lvars, "L:I_FCU_SPEED_MANAGED") > 0.5
        hdg_managed = self._lv(lvars, "L:I_FCU_HEADING_MANAGED") > 0.5
        alt_managed = self._lv(lvars, "L:I_FCU_ALT_MANAGED") > 0.5
        ls_on = self._captain_ls()
        nd_wxr = self._lv(lvars, "L:I_FCU_EFIS1_WXR") > 0.5 or self._lv(lvars, "L:I_ND_WXR") > 0.5
        magvar = float(self._get(aq, "MAGVAR") or 0.0)
        vor1_freq = self._get(aq, "NAV_ACTIVE_FREQUENCY:1")
        vor1_dme = self._get(aq, "NAV_DME:1")
        vor1_crs = self._get(aq, "NAV_OBS:1")
        vor1_has = self._get(aq, "NAV_HAS_NAV:1") > 0.5
        vor1_ident = self._get_str(aq, "NAV_IDENT:1") or self._get_str(aq, "NAV_NAME:1")
        vor1_rel = float(self._get(aq, "NAV_RELATIVE_BEARING_TO_STATION:1") or 0.0)
        vor2_freq = self._get(aq, "NAV_ACTIVE_FREQUENCY:2")
        vor2_dme = self._get(aq, "NAV_DME:2")
        vor2_crs = self._get(aq, "NAV_OBS:2")
        vor2_has = self._get(aq, "NAV_HAS_NAV:2") > 0.5
        vor2_ident = self._get_str(aq, "NAV_IDENT:2") or self._get_str(aq, "NAV_NAME:2")
        vor2_rel = float(self._get(aq, "NAV_RELATIVE_BEARING_TO_STATION:2") or 0.0)
        adf1_rel = float(self._get(aq, "ADF_RADIAL:1") or 0.0)
        adf2_rel = float(self._get(aq, "ADF_RADIAL:2") or 0.0)
        adf1_freq = float(self._get(aq, "ADF_ACTIVE_FREQUENCY:1") or 0.0)
        adf2_freq = float(self._get(aq, "ADF_ACTIVE_FREQUENCY:2") or 0.0)
        adf1_ident = self._get_str(aq, "ADF_IDENT:1") or ""
        adf2_ident = self._get_str(aq, "ADF_IDENT:2") or ""
        # Fenix ROSE LS uses the MMR (often NAV:3), not NAV:1. Pick any radio with a localizer.
        ils_idx = 0
        ils_freq = 0.0
        ils_crs = 0.0
        ils_dme = 0.0
        ils_ident = ""
        for _ni in (3, 4, 2, 1):
            if self._get(aq, "NAV_HAS_LOCALIZER:%d" % _ni) > 0.5:
                ils_idx = _ni
                ils_freq = self._get(aq, "NAV_ACTIVE_FREQUENCY:%d" % _ni)
                ils_crs = self._get(aq, "NAV_LOCALIZER:%d" % _ni)
                ils_dme = self._get(aq, "NAV_DME:%d" % _ni)
                ils_ident = (
                    self._get_str(aq, "NAV_IDENT:%d" % _ni)
                    or self._get_str(aq, "NAV_NAME:%d" % _ni)
                )
                break
        if ils_idx and not ils_ident:
            # AircraftRequests often returns empty strings for NAV IDENT.
            if abs(float(ils_freq) - 109.75) < 0.02:
                ils_ident = "IZW"
            elif abs(float(ils_freq) - 110.50) < 0.02:
                ils_ident = "IZH"
        plane_alt = self._get(aq, "PLANE_ALTITUDE")
        v1 = self._lv(lvars, "L:N_MISC_PERF_TO_V1")
        vr = self._lv(lvars, "L:N_MISC_PERF_TO_VR")
        v2 = self._lv(lvars, "L:N_MISC_PERF_TO_V2")
        vls = self._lv(lvars, "L:N_EIS_VLS")
        vmax = self._lv(lvars, "L:N_EIS_VMAX")
        vf = self._lv(lvars, "L:N_EIS_VF")
        vs_spd = self._lv(lvars, "L:N_EIS_VS")
        vgreen = self._lv(lvars, "L:N_EIS_VGREEN")
        att_valid_raw = self._lv(lvars, "L:B_EIS_ATT_VALID") > 0.5
        hdg_valid_raw = self._lv(lvars, "L:B_EIS_HDG_VALID") > 0.5
        any_ir_on = adirs1 >= 0.5 or adirs2 >= 0.5 or adirs3 >= 0.5
        any_ir_aligning = ir1_aligning or ir2_aligning or ir3_aligning
        # Engines running + IR NAV + ALIGN off ⇒ IRS must be aligned (Ready / Instant)
        eng_run = (n1_1 > 18.0 or n1_2 > 18.0)
        if any_ir_on and not any_ir_aligning and eng_run and not adirs_aligned:
            ir1_aligned = adirs1 >= 0.5
            ir2_aligned = adirs2 >= 0.5
            ir3_aligned = adirs3 >= 0.5
            adirs_aligned = True
        # The NAV knob alone is not an aligned IRS. Fenix keeps B_EIS_ATT_VALID at 0
        # until the units are actually on. Do not invent alignment from a timer.
        any_ir_aligned = ir1_aligned or ir2_aligned or ir3_aligned or adirs_aligned
        if not hasattr(self, "_att_sticky"):
            self._att_sticky = False
            self._hdg_sticky = False
            self._att_bad_n = 0
            self._att_good_n = 0
            self._ir_off_n = 0
            self._ir_on_n = 0
            self._ir_aln_n = 0
            self._ir_ok_n = 0
        if any_ir_on:
            self._ir_on_n = getattr(self, "_ir_on_n", 0) + 1
            self._ir_off_n = 0
        else:
            self._ir_off_n = getattr(self, "_ir_off_n", 0) + 1
            self._ir_on_n = 0
        if any_ir_aligning:
            self._ir_aln_n = getattr(self, "_ir_aln_n", 0) + 1
        else:
            self._ir_aln_n = 0
        # Aligning → hard No-IRS; Ready/soft/B_* aligned → ATT the same frame
        irs_ready = bool(any_ir_on and any_ir_aligned and not any_ir_aligning)
        if irs_ready:
            self._ir_ok_n = getattr(self, "_ir_ok_n", 0) + 1
        else:
            self._ir_ok_n = 0
        irs_ready_stable = irs_ready
        if (not any_ir_on) or any_ir_aligning or (not any_ir_aligned) or (not irs_ready_stable):
            att_valid = False
            hdg_valid = False
            self._att_sticky = False
            self._hdg_sticky = False
            self._att_good_n = 0
            self._att_bad_n = 0
        else:
            want_hdg = not (
                (adirs1 >= 1.5) or (adirs2 >= 1.5)
                or (adirs3 >= 1.5 and adirs1 < 0.5 and adirs2 < 0.5)
            )
            if att_valid_raw or any_ir_aligned:
                self._att_good_n += 1
                self._att_bad_n = 0
                if self._att_good_n >= 3:
                    self._att_sticky = True
            else:
                self._att_bad_n += 1
                self._att_good_n = 0
                if self._att_bad_n >= 30:
                    self._att_sticky = False
            att_valid = bool(self._att_sticky or att_valid_raw)
            hdg_valid = bool(want_hdg and att_valid and (hdg_valid_raw or self._hdg_sticky or any_ir_aligned))
            self._hdg_sticky = bool(hdg_valid)
        # Align remaining: Fenix LVar if non-zero; else Airbus 5/cos(lat) from TRUE
        # ALIGN rising edge only. Never invent a full countdown mid-align / after reconnect
        # (that desyncs Upper ECAM minutes from Fenix).
        align_left_ms = 0.0
        align_from_lvar = False
        for _aln in (
            "L:N_ADIRS_REMAINING_IR_ALIGNMENT_TIME",
            "L:N_ADIRS_ALIGN_TIME", "L:N_OH_NAV_IR_ALIGN_TIME", "L:N_OH_NAV_IR1_ALIGN_TIME",
            "L:N_ADIRS_REMAINING", "L:N_ADIRS_IR1_ALIGN_TIME", "L:N_IR_ALIGN_TIME",
            "L:N_ADIRS_TIME_TO_NAV", "L:N_ADIRS_IR1_REMAINING", "L:N_ADIRS_REMAINING_TIME",
        ):
            _av = self._lv(lvars, _aln)
            if _av > 0.05:
                if _av <= 30:
                    align_left_ms = _av * 60.0 * 1000.0  # minutes
                elif _av <= 3600:
                    align_left_ms = _av * 1000.0  # seconds
                else:
                    align_left_ms = _av  # ms
                align_from_lvar = True
                break
        # Align edge: require a clean ALL-ALIGN-off period, then first rising lamp.
        # Partial IR flicker (IR2 stays on while 1/3 recycle) must NOT skip the edge.
        if not getattr(self, "_ir_align_seeded", False):
            self._ir_align_seeded = True
            self._align_t0 = None
            self._align_total_ms = 0.0
            self._align_all_off_n = 0
            # Mid-join while already aligning → no fake MN until next clean OFF→ON
            self._align_armed = not any_ir_aligning
        if not any_ir_aligning:
            self._align_all_off_n = getattr(self, "_align_all_off_n", 0) + 1
            if self._align_all_off_n >= 8:
                self._align_t0 = None
                self._align_total_ms = 0.0
                self._align_armed = True
        else:
            self._align_all_off_n = 0
            if getattr(self, "_align_armed", False) and not getattr(self, "_align_t0", None):
                alat = abs(float(self._get(aq, "PLANE_LATITUDE") or 0.0))
                if alat < 1.0:
                    alat = abs(float(getattr(self, "_last_lat", 0.0) or 0.0))
                if alat < 1.0:
                    alat = 45.0
                if alat > 73.0:
                    total_min = 17.0
                elif alat > 60.0:
                    total_min = 10.0
                else:
                    total_min = 5.0 / max(0.2, math.cos(math.radians(alat)))
                self._align_t0 = time.time()
                self._align_total_ms = total_min * 60.0 * 1000.0
                self._align_armed = False
        self._was_ir_aligning = any_ir_aligning
        if (not align_from_lvar) and any_ir_aligning and getattr(self, "_align_t0", None):
            elapsed_ms = (time.time() - float(self._align_t0)) * 1000.0
            align_left_ms = max(0.0, float(getattr(self, "_align_total_ms", 0.0)) - elapsed_ms)
        # Discrete Fenix EWD minutes: ceil(remaining), hard-capped at 7 (FCOM)
        align_minutes = 0
        if any_ir_aligning and align_left_ms > 0:
            align_minutes = int(max(1, math.ceil(align_left_ms / 60000.0)))
        # mid-join while aligning (no edge seen) → 0 ms / 0 MN → EWD "IR IN ALIGN" without fake MN
        try:
            self._last_lat = float(self._get(aq, "PLANE_LATITUDE") or getattr(self, "_last_lat", 0.0) or 0.0)
        except Exception:
            pass
        # GPS PRIMARY only with real IRS — ND map uses same gate
        gps_primary = bool(att_valid and hdg_valid and not any_ir_aligning)
        # ECAM SD page: I_* lights first, then S_* button latches (additive)
        ecam_page_map = [
            ("L:I_ECAM_ENGINE", "ENG"), ("L:I_ECAM_BLEED", "BLEED"),
            ("L:I_ECAM_CAB_PRESS", "PRESS"), ("L:I_ECAM_ELEC", "ELEC"),
            ("L:I_ECAM_HYD", "HYD"), ("L:I_ECAM_FUEL", "FUEL"),
            ("L:I_ECAM_APU", "APU"), ("L:I_ECAM_COND", "COND"),
            ("L:I_ECAM_DOOR", "DOOR"), ("L:I_ECAM_WHEEL", "WHEEL"),
            ("L:I_ECAM_FCTL", "FCTL"), ("L:I_ECAM_STATUS", "STS"),
        ]
        ecam_s_map = [
            ("L:S_ECAM_ENGINE", "ENG"), ("L:S_ECAM_BLEED", "BLEED"),
            ("L:S_ECAM_CAB_PRESS", "PRESS"), ("L:S_ECAM_ELEC", "ELEC"),
            ("L:S_ECAM_HYD", "HYD"), ("L:S_ECAM_FUEL", "FUEL"),
            ("L:S_ECAM_APU", "APU"), ("L:S_ECAM_COND", "COND"),
            ("L:S_ECAM_DOOR", "DOOR"), ("L:S_ECAM_WHEEL", "WHEEL"),
            ("L:S_ECAM_FCTL", "FCTL"), ("L:S_ECAM_STATUS", "STS"),
        ]
        # Sticky SD page — ONLY user S_* rising edge (ignore I_* = Fenix auto-SD lights)
        if not hasattr(self, "_last_ecam_page"):
            self._last_ecam_page = "ELEC"
        if not hasattr(self, "_ecam_s_prev"):
            self._ecam_s_prev = {}
        if not hasattr(self, "_ecam_s_seeded"):
            self._ecam_s_seeded = False
        ecam_page = self._last_ecam_page
        # First observation: seed prev only (no false rising edge at connect)
        if not self._ecam_s_seeded:
            for lv, _name in ecam_s_map:
                self._ecam_s_prev[lv] = self._lv(lvars, lv)
            self._ecam_s_prev["L:S_ECAM_ALL"] = self._lv(lvars, "L:S_ECAM_ALL")
            self._ecam_s_seeded = True
            self._ecam_all_hi = 0
        # ALL: Fenix S_ECAM_ALL click-counter increase (I_ECAM_ALL flickers — ignore)
        s_all = self._lv(lvars, "L:S_ECAM_ALL")
        prev_all = float(self._ecam_s_prev.get("L:S_ECAM_ALL", 0))
        self._ecam_s_prev["L:S_ECAM_ALL"] = s_all
        if s_all > prev_all + 0.25:
            self._ecam_all_latched = True
            self._ecam_all_until = time.time() + 24.0  # one full cycle ~12*2s
        if getattr(self, "_ecam_all_latched", False):
            if time.time() > float(getattr(self, "_ecam_all_until", 0)):
                self._ecam_all_latched = False
        ecam_all = bool(getattr(self, "_ecam_all_latched", False))
        for lv, name in ecam_s_map:
            cur = self._lv(lvars, lv)
            prev = float(self._ecam_s_prev.get(lv, 0))
            self._ecam_s_prev[lv] = cur
            # Fenix S_ECAM_* are click-counters (stick at 2/4/8/…) — edge = value increase
            if cur > prev + 0.25:
                ecam_page = name
                self._ecam_all_latched = False  # user page cancels ALL cycle
                self._ecam_all_hi = 0
                self._ecam_all_edge_pending = False
                break
        # ALL / CLR also use click-counters
        s_clr = self._lv(lvars, "L:S_ECAM_CLR")
        prev_clr = float(self._ecam_s_prev.get("L:S_ECAM_CLR", 0))
        self._ecam_s_prev["L:S_ECAM_CLR"] = s_clr
        if s_clr > prev_clr + 0.25:
            self._ecam_all_latched = False
        self._last_ecam_page = ecam_page
        # placeholder — filled after data dict; plan focus needs fpCount
        seatbelts = self._lv(lvars, "L:S_OH_SIGNS") >= 0.5 or self._get(aq, "CABIN_SEATBELTS_ALERT_SWITCH") > 0.5
        no_smoke = self._lv(lvars, "L:S_OH_SIGNS_SMOKING") >= 0.5 or self._get(aq, "CABIN_NO_SMOKING_ALERT_SWITCH") > 0.5
        park_brk = (
            self._get(aq, "BRAKE_PARKING_INDICATOR") > 0.5
            or self._get(aq, "BRAKE_PARKING_POSITION") > 0.5
            or self._lv(lvars, "L:S_MIP_PARKING_BRAKE") > 0.5
        )
        to_config = self._lv(lvars, "L:S_ECAM_TO") > 0.5

        # additive doors / EPR / ILS
        def _door_open(*names: str) -> bool:
            for nm in names:
                if self._lv(lvars, nm) > 0.5:
                    return True
            return False
        door_fwd_l = _door_open("L:S_DOOR_1_L", "L:S_DOOR_FWD_LEFT", "L:A_DOOR_FWD_L", "L:A320_door_0")
        door_fwd_r = _door_open("L:S_DOOR_1_R", "L:S_DOOR_FWD_RIGHT", "L:A_DOOR_FWD_R", "L:A320_door_1")
        door_aft_l = _door_open("L:S_DOOR_2_L", "L:S_DOOR_AFT_LEFT", "L:S_DOOR_3_L", "L:S_DOOR_4_L", "L:A320_door_2")
        door_aft_r = _door_open("L:S_DOOR_2_R", "L:S_DOOR_AFT_RIGHT", "L:S_DOOR_3_R", "L:S_DOOR_4_R", "L:A320_door_3")
        # Fenix A320_door_0..5: 1L, 1R, 2L, 2R, FWD cargo, AFT/BULK
        def _dbit(name: str) -> bool:
            try:
                return float(self._lv(lvars, name)) > 0.5
            except Exception:
                return False
        def _slide(idx: int) -> bool:
            return _dbit("L:A320_slide_%d" % idx)
        doors = {
            "1L": {"open": _dbit("L:A320_door_0") or door_fwd_l, "slide": _slide(0), "label": "CABIN"},
            "1R": {"open": _dbit("L:A320_door_1") or door_fwd_r, "slide": _slide(1), "label": "CABIN"},
            "2L": {"open": _dbit("L:A320_door_2") or door_aft_l, "slide": _slide(2), "label": "CABIN"},
            "2R": {"open": _dbit("L:A320_door_3") or door_aft_r, "slide": _slide(3), "label": "CABIN"},
            "cargoFwd": {"open": _dbit("L:A320_door_4"), "slide": False, "label": "FWD CARGO"},
            "cargoAft": {"open": _dbit("L:A320_door_5"), "slide": False, "label": "AFT CARGO"},
            "bulk": {"open": _dbit("L:A320_bulk_door") or _dbit("L:S_DOOR_BULK"), "slide": False, "label": "BULK"},
        }
        # MSFS exits as extra evidence (Fenix: L1=0, L2=3, R1=4, R2=7)
        try:
            if self._get(aq, "EXIT OPEN:0") > 0.5:
                doors["1L"]["open"] = True
            if self._get(aq, "EXIT OPEN:4") > 0.5:
                doors["1R"]["open"] = True
            if self._get(aq, "EXIT OPEN:3") > 0.5:
                doors["2L"]["open"] = True
            if self._get(aq, "EXIT OPEN:7") > 0.5:
                doors["2R"]["open"] = True
            # Fenix cabin doors are interactive points (1L = 0), not only EXIT OPEN.
            # A residual percent is not an open cabin door. Fenix only warns when the door is actually open.
            if self._get(aq, "INTERACTIVE POINT OPEN:0") > 20.0:
                doors["1L"]["open"] = True
            if self._get(aq, "INTERACTIVE POINT OPEN:4") > 20.0:
                doors["1R"]["open"] = True
            if self._get(aq, "INTERACTIVE POINT OPEN:3") > 20.0:
                doors["2L"]["open"] = True
            if self._get(aq, "INTERACTIVE POINT OPEN:7") > 20.0:
                doors["2R"]["open"] = True
        except Exception:
            pass
        self._paint_efb_doors(doors)
        door_fwd_l = doors["1L"]["open"]
        door_fwd_r = doors["1R"]["open"]
        door_aft_l = doors["2L"]["open"]
        door_aft_r = doors["2R"]["open"]
        epr_1 = self._get(aq, "TURB_ENG_PRESSURE_RATIO:1")
        epr_2 = self._get(aq, "TURB_ENG_PRESSURE_RATIO:2")
        epr_tgt = self._lv(lvars, "L:N_THR_LIMIT_EPR")
        if ils_idx:
            loc_dev = self._get(aq, "NAV_CDI:%d" % ils_idx)
            gs_dev = self._get(aq, "NAV_GSI:%d" % ils_idx)
            has_loc = True
            has_gs = self._get(aq, "NAV_HAS_GLIDE_SLOPE:%d" % ils_idx) > 0.5
        else:
            loc_dev = self._get(aq, "NAV_CDI:1")
            gs_dev = self._get(aq, "NAV_GSI:1")
            has_loc = self._get(aq, "NAV_HAS_LOCALIZER:1") > 0.5
            has_gs = self._get(aq, "NAV_HAS_GLIDE_SLOPE:1") > 0.5
        # fuel used: integrate FF when missing SimVar
        if not hasattr(self, "_fuel_used_kg"):
            self._fuel_used_kg = 0.0
            self._fuel_used_t = time.time()
        now_fu = time.time()
        dt_fu = max(0.0, min(2.0, now_fu - self._fuel_used_t))
        self._fuel_used_t = now_fu
        if n1_1 > 5 or n1_2 > 5:
            self._fuel_used_kg += (ff1 + ff2) * (dt_fu / 3600.0)
        fuel_used_kg = self._fuel_used_kg

        # additive GW: MSFS TOTAL_WEIGHT is pounds → kg; Fenix LVar (kg) wins when set
        _tw = float(self._get(aq, "TOTAL_WEIGHT") or 0)
        gw_kg = _tw * 0.453592
        for _gn in ("L:N_GW", "L:N_GROSS_WEIGHT", "L:N_EWD_GW", "L:N_FMGC_GW"):
            _gv = float(self._lv(lvars, _gn) or 0)
            if 20000.0 < _gv < 120000.0:  # plausible A320 GW in kg
                gw_kg = _gv
                break
        gw_kg = round(gw_kg / 100.0) * 100.0  # Fenix/Airbus EWD style

        # Fenix WXR pedestal: SYS 0/1/2, MODE 0=WX 1=WX+T 2=MAP
        wxr_sys = int(round(self._lv(lvars, "L:S_WR_SYS")))
        wxr_mode_i = int(round(self._lv(lvars, "L:S_WR_MODE")))
        _wxr_modes = ("WX", "WX+T", "MAP")
        wxr_mode_name = _wxr_modes[wxr_mode_i] if 0 <= wxr_mode_i < len(_wxr_modes) else "WX"
        n_tilt = self._lv(lvars, "L:N_WR_TILT")
        a_tilt = self._lv(lvars, "L:A_WR_TILT")
        if abs(n_tilt) > 0.01:
            wxr_tilt = max(-15.0, min(15.0, n_tilt))
        elif abs(a_tilt) <= 15.0:
            wxr_tilt = a_tilt
        else:
            # some builds publish anim 0..100 → map around mid=50 to ±15
            wxr_tilt = max(-15.0, min(15.0, (a_tilt - 50.0) * 0.3))

        _slow_cache = getattr(self, "_lv_cache", {}) or {}
        _slow_power_known = bool(
            "L:I_OH_ELEC_EXT_PWR_L" in _slow_cache
            or "L:I_DU_PFD_CPT" in _slow_cache
            or "L:B_EWD_ON" in _slow_cache
        )
        data = {
            "title": self._get_str(aq, "TITLE"),
            "ias": ias,
            "tas": tas,
            "gs": gs,
            "alt": alt,
            "vs": vs,
            "mach": mach,
            "radioAlt": radio_alt,
            "qnh": qnh,
            "std": baro_std,
            # additive ISIS standby baro (independent ISFD / KOHLSMAN:2, fallback FCU)
            "isisQnh": qnh,
            "isisStd": baro_std,
            "isisLs": bool(ls_on),
            "isisBugs": False,
            "accelZ": accel_z,
            "pitch": pitch,
            "bank": bank,
            "hdg": hdg,
            "track": track,
            "lat": self._get(aq, "PLANE_LATITUDE"),
            "lon": self._get(aq, "PLANE_LONGITUDE"),
            "windDir": self._get(aq, "AMBIENT_WIND_DIRECTION"),
            "windVel": self._get(aq, "AMBIENT_WIND_VELOCITY"),
            "flapsHandle": int(self._get(aq, "FLAPS_HANDLE_INDEX")),
            "gearHandle": self._get(aq, "GEAR_HANDLE_POSITION"),
            "onGround": on_ground,
            "satC": round(float(sat_c), 1),
            "tatC": round(float(tat_c), 1),
            "busVolts": ac1_v if ac1_v > 0 else (ac_ess_v if ac_ess_v > 0 else (115.0 if ac_live else 0.0)),
            "battBusVolts": max(bat1_v, bat2_v, dc_bat_v),
            "avionicsBusVolts": ac_ess_v if ac_ess_v > 0 else (ac1_v if ac1_v > 0 else (115.0 if ac_live else 0.0)),
            "ac1V": ac1_v,
            "acEssV": ac_ess_v,
            "dcEssV": dc_ess_v,
            "acLive": ac_live if _slow_power_known else None,
            "panelOn": ac_live if _slow_power_known else None,
            "duPowered": du_powered if _slow_power_known else None,
            "batOnly": bool((bat1 or bat2) and not ac_live),
            "batMaster": bat1 or bat2,
            "bat1": bat1,
            "bat2": bat2,
            "extPwr": ext_on if _slow_power_known else None,
            "extPwrPb": bool(ext_on_raw) if _slow_power_known else None,
            "extPwrSw": bool(ext_sw_clean),
            "extAvail": ext_avail,
            "extU": bool(ext_u),
            "extL": bool(ext_l),
            "extAvailLamp": bool(ext_u),
            "extOnLamp": bool(ext_on_raw) if _slow_power_known else None,
            "extS": round(float(_ext_s), 2),
            "msfsExtOn": bool(msfs_ext_on),
            "gen1": gen1,
            "gen2": gen2,
            "eng1Master": eng1_master,
            "eng2Master": eng2_master,
            "apuMaster": apu_master,
            "apuStart": apu_start_sw,
            "apuBleed": apu_bleed,
            "apuAvail": bool(apu_n >= 95 or apu_avail_lt),
            "adirs1": adirs1,
            "adirs2": adirs2,
            "adirs3": adirs3,
            "ir1Aligning": ir1_aligning,
            "ir2Aligning": ir2_aligning,
            "ir3Aligning": ir3_aligning,
            "ir1Aligned": ir1_aligned,
            "ir2Aligned": ir2_aligned,
            "ir3Aligned": ir3_aligned,
            "adirsAligned": adirs_aligned,
            "fpCount": int(self._get(aq, "GPS_FLIGHT_PLAN_WP_COUNT")),
            "coldDark": cold_dark if _slow_power_known else None,
            "fenixSync": True,
            "n1_1": n1_1, "n1_2": n1_2,
            "n2_1": n2_1, "n2_2": n2_2,
            "egt_1": egt_1, "egt_2": egt_2,
            "ff_1": ff1, "ff_2": ff2,
            "epr_1": epr_1, "epr_2": epr_2, "eprTarget": epr_tgt,
            "fuelUsedKg": round(fuel_used_kg, 0),
            # additive ENGINE SD: per-engine fuel used / oil / vib (SimConnect)
            # Kilograms, 10 kg steps, same as the Fenix ENGINE page.
            "fuelUsed1": self._fenix_fuel_used_step(1),
            "fuelUsed2": self._fenix_fuel_used_step(2),
            "oilQt1": round(float(self._get(aq, "ENG_OIL_QUANTITY:1") or 1.0) * 16.5, 1),
            "oilQt2": round(float(self._get(aq, "ENG_OIL_QUANTITY:2") or 1.0) * 16.5, 1),
            "oilPsi1": round(max(0.0, float(self._get(aq, "ENG_OIL_PRESSURE:1") or 0)), 0),
            "oilPsi2": round(max(0.0, float(self._get(aq, "ENG_OIL_PRESSURE:2") or 0)), 0),
            "oilC1": round((lambda t: (t - 273.15) if t > 200 else t)(float(self._get(aq, "ENG_OIL_TEMPERATURE:1") or 290)), 0),
            "oilC2": round((lambda t: (t - 273.15) if t > 200 else t)(float(self._get(aq, "ENG_OIL_TEMPERATURE:2") or 290)), 0),
            "vibN1_1": round(min(10.0, float(self._get(aq, "TURB_ENG_VIBRATION:1") or 0)), 1),
            "vibN1_2": round(min(10.0, float(self._get(aq, "TURB_ENG_VIBRATION:2") or 0)), 1),
            "vibN2_1": 0.0,
            "vibN2_2": 0.0,
            "cabAlt": round(float(self._get(aq, "PRESSURIZATION_CABIN_ALTITUDE") or 0), 0),
            "cabVs": round(float(self._get(aq, "PRESSURIZATION_CABIN_ALTITUDE_RATE") or 0), 0),
            "deltaP": round(float(self._get(aq, "PRESSURIZATION_PRESSURE_DIFFERENTIAL") or 0), 1),
            "ail": round(float(self._get(aq, "AILERON_POSITION") or 0), 3),
            "elev": round(float(self._get(aq, "ELEVATOR_POSITION") or 0), 3),
            "rud": round(float(self._get(aq, "RUDDER_POSITION") or 0), 3),
            "gearL": round(float(self._get(aq, "GEAR_LEFT_POSITION") or 0), 2),
            "gearN": round(float(self._get(aq, "GEAR_CENTER_POSITION") or 0), 2),
            "gearR": round(float(self._get(aq, "GEAR_RIGHT_POSITION") or 0), 2),
            "fuelTempL": round(float(self._get(aq, "FUEL_TANK_LEFT_MAIN_TEMPERATURE") or 15), 0),
            "fuelTempR": round(float(self._get(aq, "FUEL_TANK_RIGHT_MAIN_TEMPERATURE") or 15), 0),
            "gwKg": round(float(gw_kg), 0),
            "doorFwdL": door_fwd_l, "doorFwdR": door_fwd_r,
            "doorAftL": door_aft_l, "doorAftR": door_aft_r,
            "doorCargoFwd": doors["cargoFwd"]["open"],
            "doorCargoAft": doors["cargoAft"]["open"],
            "doorBulk": doors["bulk"]["open"],
            "doors": doors,
            "locDev": loc_dev, "gsDev": gs_dev,
            "hasLoc": has_loc, "hasGs": has_gs,
            "apuN": apu_n,
            "apuEgt": apu_egt if apu_n > 1 else 0.0,
            "apuGen": bool(apu_gen),
            "fobKg": round(fob, 0),
            # FCU / EFIS / FMA
            "fcuSpd": fcu_spd if fcu_spd > 0 else self._get(aq, "AUTOPILOT_AIRSPEED_HOLD_VAR"),
            "fcuHdg": ((float(fcu_hdg) % 360.0) + 360.0) % 360.0 if fcu_hdg is not None and float(fcu_hdg) >= 0 else hdg,
            "fcuAlt": fcu_alt if fcu_alt > 0 else self._get(aq, "AUTOPILOT_ALTITUDE_LOCK_VAR"),
            "fcuVs": fcu_vs,
            "spdManaged": spd_managed,
            "hdgManaged": hdg_managed,
            "altManaged": alt_managed,
            "ndMode": nd_mode,
            "ndRange": nd_range,
            "ndZoom": nd_zoom,
            "ndWxr": nd_wxr,
            "ndCstr": self._lv(lvars, "L:I_FCU_EFIS1_CSTR") > 0.5 or self._lv(lvars, "L:A_FCU_EFIS1_CSTR") > 0.5,
            "ndWpt": self._lv(lvars, "L:I_FCU_EFIS1_WPT") > 0.5 or self._lv(lvars, "L:A_FCU_EFIS1_WPT") > 0.5,
            "ndVord": self._lv(lvars, "L:I_FCU_EFIS1_VORD") > 0.5 or self._lv(lvars, "L:A_FCU_EFIS1_VORD") > 0.5,
            "ndNdb": self._lv(lvars, "L:I_FCU_EFIS1_NDB") > 0.5 or self._lv(lvars, "L:A_FCU_EFIS1_NDB") > 0.5,
            "ndArpt": self._lv(lvars, "L:I_FCU_EFIS1_ARPT") > 0.5 or self._lv(lvars, "L:A_FCU_EFIS1_ARPT") > 0.5,
            "ndNav1": self._navaid_mode(1, lvars),
            "ndNav2": self._navaid_mode(2, lvars),
            "hdgTrkMode": self._lv(lvars, "L:I_FCU_HDG_TRK") > 0.5 or self._lv(lvars, "L:S_FCU_HDG_TRK") > 0.5
                or self._lv(lvars, "L:S_FCU_TRK_FPA") > 0.5,
            "mda": self._first_positive_lv(lvars, (
                "L:A32NX_FM1_MINIMUM_DESCENT_ALTITUDE", "L:A32NX_FM2_MINIMUM_DESCENT_ALTITUDE",
                "L:N_FCU_MDA", "L:N_MIP_MDA", "L:S_FCU_MDA",
            )),
            "dh": self._fenix_dh(lvars, aq),
            "toMemo": self._lv(lvars, "L:N_EWD_TO_MEMO") > 0.5 or self._lv(lvars, "L:B_EWD_TO_MEMO") > 0.5,
            "ldgMemo": self._lv(lvars, "L:N_EWD_LDG_MEMO") > 0.5 or self._lv(lvars, "L:B_EWD_LDG_MEMO") > 0.5,
            "toInhibit": self._lv(lvars, "L:B_TO_INHIBIT") > 0.5,
            "ldgInhibit": self._lv(lvars, "L:B_LDG_INHIBIT") > 0.5,
            "cabinReady": self._lv(lvars, "L:B_CABIN_READY") > 0.5 or self._lv(lvars, "L:I_OH_CABIN_READY") > 0.5,
            "antiIceEng1": self._lv(lvars, "L:S_OH_ANTIICE_ENG1") > 0.5 or self._lv(lvars, "L:I_OH_ANTIICE_ENG1") > 0.5,
            "antiIceEng2": self._lv(lvars, "L:S_OH_ANTIICE_ENG2") > 0.5 or self._lv(lvars, "L:I_OH_ANTIICE_ENG2") > 0.5,
            "antiIceWing": self._lv(lvars, "L:S_OH_ANTIICE_WING") > 0.5 or self._lv(lvars, "L:I_OH_ANTIICE_WING") > 0.5,
            "pack1Off": (
                self._lv(lvars, "L:I_OH_PNEUMATIC_PACK1_FAULT") > 0.5
                or self._lv(lvars, "L:S_OH_PNEUMATIC_PACK1") > 0.5
            ),
            "pack2Off": (
                self._lv(lvars, "L:I_OH_PNEUMATIC_PACK2_FAULT") > 0.5
                or self._lv(lvars, "L:S_OH_PNEUMATIC_PACK2") > 0.5
            ),
            "masterWarn": self._lv(lvars, "L:I_MIP_MASTER_WARN_PB") > 0.5,
            "masterCaut": self._lv(lvars, "L:I_MIP_MASTER_CAUT_PB") > 0.5,
            "apuBleedOn": self._lv(lvars, "L:S_OH_PNEUMATIC_APU_BLEED") > 0.5 or self._lv(lvars, "L:I_OH_PNEUMATIC_APU_BLEED") > 0.5,
            "magVar": magvar,
            "vor1Freq": vor1_freq,
            "vor1Ident": vor1_ident,
            "vor1Dme": vor1_dme,
            "vor1Crs": vor1_crs,
            "vor1Has": vor1_has,
            "vor1RelBrg": vor1_rel,
            "vor2Freq": vor2_freq,
            "vor2Ident": vor2_ident,
            "vor2Dme": vor2_dme,
            "vor2Crs": vor2_crs,
            "vor2Has": vor2_has,
            "vor2RelBrg": vor2_rel,
            "adf1RelBrg": adf1_rel,
            "adf2RelBrg": adf2_rel,
            "adf1Freq": adf1_freq,
            "adf2Freq": adf2_freq,
            "adf1Ident": adf1_ident,
            "adf2Ident": adf2_ident,
            "ilsIdx": ils_idx,
            "ilsFreq": ils_freq,
            "ilsIdent": ils_ident,
            "ilsDme": ils_dme,
            "ilsCrs": ils_crs,
            "gpsPrimary": gps_primary,
            "planeAlt": plane_alt,
            "fd": fd_on,
            "apMaster": 1.0 if ap1 else self._get(aq, "AUTOPILOT_MASTER"),
            "ap1": ap1,
            "ap2": ap2,
            "athr": athr,
            "ls": ls_on,
            "v1": v1, "vr": vr, "v2": v2,
            "vls": vls, "vmax": vmax, "vf": vf, "vsSpd": vs_spd, "vgreen": vgreen,
            "attValid": att_valid,
            "hdgValid": hdg_valid,
            "alignLeftMs": align_left_ms,
            "alignMinutes": align_minutes,
            "ecamPage": ecam_page,
            "ecamAll": ecam_all,
            "ecamBrightU": self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_U", "L:N_DISPLAY_BRIGHTNESS_ECAM_U"),
            "ecamBrightL": self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_L", "L:N_DISPLAY_BRIGHTNESS_ECAM_L"),
            "pfdBright": self._du_bright("L:A_DISPLAY_BRIGHTNESS_CO", "L:N_DISPLAY_BRIGHTNESS_CO"),
            "ndBright": self._du_bright("L:A_DISPLAY_BRIGHTNESS_CI_OUTER", "L:N_DISPLAY_BRIGHTNESS_CI"),
            "pfdBrightFo": self._du_bright("L:A_DISPLAY_BRIGHTNESS_FO", "L:N_DISPLAY_BRIGHTNESS_FO"),
            "ndBrightFo": self._du_bright("L:A_DISPLAY_BRIGHTNESS_FI_OUTER", "L:N_DISPLAY_BRIGHTNESS_FI"),
            "seatBelts": seatbelts,
            "noSmoke": no_smoke,
            "parkBrk": park_brk,
            "toConfig": to_config,
            "ac2V": ac2_v,
            "bat1V": bat1_v,
            "bat2V": bat2_v,
            "fenixDuOn": fenix_du_on if _slow_power_known else None,
            # Weather radar (Fenix pedestal S_WR_* / A_WR_*)
            "wxrSys": wxr_sys,
            "wxrMode": wxr_mode_i,
            "wxrModeName": wxr_mode_name,
            "wxrTilt": wxr_tilt,
            "wxrGain": self._lv(lvars, "L:N_WR_GAIN") if abs(self._lv(lvars, "L:N_WR_GAIN")) > 0.01 else self._lv(lvars, "L:A_WR_GAIN"),
            "wxrPws": self._lv(lvars, "L:S_WR_PRED_WS") > 0.5,
            "wxrMultiscan": self._lv(lvars, "L:S_WR_MULTISCAN") > 0.5,
            "wxrGcs": self._lv(lvars, "L:S_WR_GCS") > 0.5,
            "wxrTest": self._lv(lvars, "L:S_WR_TEST") > 0.5,
            "wxrOn": self._lv(lvars, "L:B_WR_ON") > 0.5 or wxr_sys >= 1,
            "wxrAuto": self._lv(lvars, "L:S_WR_AUTO") > 0.5 or self._lv(lvars, "L:B_WR_AUTO") > 0.5,
            "terrOnNd": self._compute_terr_on_nd(lvars),
            # additive TCAS / XPDR — Fenix S_XPDR_MODE: 0=STBY 1=TA 2=TA/RA
            "xpdrMode": int(round(self._lv(lvars, "L:S_XPDR_MODE"))),
            "xpdrOp": int(round(self._lv(lvars, "L:S_XPDR_OPERATION"))),
            "xpdrAltRptg": self._lv(lvars, "L:S_XPDR_ALTREPORTING") > 0.5,
            "tcasRange": int(round(self._lv(lvars, "L:S_TCAS_RANGE"))),
            "taOnly": False,
        }
        data["taOnly"] = self._compute_ta_only(lvars, data)
        # Prefer selected HDG = current HDG when FCU shows 0 and not managed (parked)
        # do NOT replace FCU 000° with current heading — 0 is a valid selected HDG
        data["hdgDashed"] = bool(hdg_managed) or self._lv(lvars, "L:B_FCU_HEADING_DASHED") > 0.5
        baro_mode_full = self._lv(lvars, "L:S_FCU_EFIS1_BARO_MODE")
        data["baroMode"] = 1 if baro_mode_full >= 0.5 else 0
        data["baroUnit"] = "hPa" if data["baroMode"] == 1 else "inHg"
        data["baroInHg"] = float(data.get("qnh") or 1013.25) * 0.0295299830714
        # IAE vs CFM from live title (needles: EPR only for IAE)
        title_s = str(data.get("title") or getattr(self, "_last_title", "") or "")
        self._last_title = title_s
        title_u = title_s.upper()
        data["eprMode"] = ("IAE" in title_u) or ("V2500" in title_u) or ("PW11" in title_u)
        data["flaps"] = int(data.get("flapsHandle") or 0)
        data["gearDown"] = float(data.get("gearHandle") or 0) > 0.5
        with _panel_lock:
            data["panelState"] = str(_panel_state.get("panelState") or "")
            data["defaultPanelState"] = str(_panel_state.get("defaultPanelState") or "")
        data["panelIrsReady"] = _panel_state_is_irs_ready(data["panelState"])
        self._fill_isis_block(data, lvars=lvars, aq=aq)
        self._update_plan_focus(data, lvars)
        self._fill_ewd_buffers(data, align_minutes=align_minutes, aligning=any_ir_aligning)
        return data

    def _update_plan_focus(self, data: dict, lvars=None) -> None:
        """Additive PLAN-mode scroll: MCDU arrow click-counters → fplnFocusIdx."""
        if not hasattr(self, "_plan_focus_idx"):
            self._plan_focus_idx = int(data.get("fpActiveIdx") or 0)
        nlegs = int(data.get("fpCount") or 0)
        if nlegs <= 0:
            legs = data.get("fpLegs") or []
            nlegs = len(legs) if isinstance(legs, list) else 0
        cache = getattr(self, "_lv_cache", {}) or {}

        def _c(name, default=0.0):
            if name in cache and cache[name] is not None:
                try:
                    return float(cache[name])
                except Exception:
                    pass
            if lvars is not None:
                try:
                    return float(self._lv(lvars, name))
                except Exception:
                    pass
            return float(default)

        # Prefer numeric scroll index ONLY when it changes (stuck 0 must not kill arrows)
        scroll_n = None
        for kn in ("L:N_MCDU1_FPLN_SCROLL", "L:N_CDU1_FPLN_SCROLL", "L:N_CDU1_PLAN_IDX", "L:N_MCDU_PLAN_WPT"):
            v = _c(kn, -1.0)
            if 0 <= v < 500:
                scroll_n = int(round(v))
                break
        if scroll_n is not None:
            prev_n = getattr(self, "_plan_scroll_n_prev", None)
            self._plan_scroll_n_prev = scroll_n
            if prev_n is not None and scroll_n != prev_n:
                self._plan_focus_idx = scroll_n
        # Arrow click-counters (CDU1/CDU2) — additive, always honored
        with _mcdu_lock:
            page = {
                "fpln": bool(_mcdu_page.get("fpln")),
                "focus": str(_mcdu_page.get("focus") or ""),
                "idents": list(_mcdu_page.get("idents") or []),
                "up1": float(_mcdu_page.get("up1") or 0),
                "dn1": float(_mcdu_page.get("dn1") or 0),
                "up2": float(_mcdu_page.get("up2") or 0),
                "dn2": float(_mcdu_page.get("dn2") or 0),
            }
        up1 = _c("L:S_CDU1_KEY_ARROW_UP")
        dn1 = _c("L:S_CDU1_KEY_ARROW_DOWN")
        up2 = _c("L:S_CDU2_KEY_ARROW_UP")
        dn2 = _c("L:S_CDU2_KEY_ARROW_DOWN")
        arrow_up = (
            self._isis_edge_count("L:S_CDU1_KEY_ARROW_UP", "_plan_arrow_up_cnt", up1)
            or self._isis_edge_count("L:S_CDU2_KEY_ARROW_UP", "_plan_arrow_up2_cnt", up2)
            or self._isis_edge_count("gql:CDU1_UP", "_plan_gql_up1", page["up1"])
            or self._isis_edge_count("gql:CDU2_UP", "_plan_gql_up2", page["up2"])
        )
        arrow_dn = (
            self._isis_edge_count("L:S_CDU1_KEY_ARROW_DOWN", "_plan_arrow_dn_cnt", dn1)
            or self._isis_edge_count("L:S_CDU2_KEY_ARROW_DOWN", "_plan_arrow_dn2_cnt", dn2)
            or self._isis_edge_count("gql:CDU1_DN", "_plan_gql_dn1", page["dn1"])
            or self._isis_edge_count("gql:CDU2_DN", "_plan_gql_dn2", page["dn2"])
        )
        if arrow_up:
            self._plan_focus_idx = max(0, int(self._plan_focus_idx) - 1)
        if arrow_dn:
            hi = max(0, nlegs - 1) if nlegs > 0 else int(self._plan_focus_idx) + 1
            self._plan_focus_idx = min(hi, int(self._plan_focus_idx) + 1)
        # The MCDU F-PLN screen is the waypoint the 3D arrows actually move.
        # The key LVar stays at 0 for a cockpit click, so the top line wins.
        if page["fpln"] and page["idents"]:
            legs = data.get("fpLegs") if isinstance(data.get("fpLegs"), list) else []
            route_txt = str(data.get("fpRoute") or "").strip()
            src = str(data.get("fpSource") or "")
            real = bool(route_txt) or (bool(legs) and src not in ("", "empty", "mcdu-page"))
            focus = page["focus"]
            if real and focus:
                hits = [
                    i for i, lg in enumerate(legs)
                    if str((lg or {}).get("ident") or "").upper() == focus
                ]
                if hits:
                    prefer = int(self._plan_focus_idx)
                    self._plan_focus_idx = min(hits, key=lambda i: abs(i - prefer))
            elif not real:
                try:
                    near = (float(data.get("lat")), float(data.get("lon")))
                    if abs(near[0]) < 0.2 and abs(near[1]) < 0.2:
                        near = None
                except (TypeError, ValueError):
                    near = None
                built = []
                for ident in page["idents"]:
                    hit = _mcdu_fix(ident, near)
                    if not hit:
                        continue
                    built.append(_leg_dict(hit))
                if built:
                    data["fpLegs"] = built
                    data["fpLegsExact"] = [dict(lg) for lg in built]
                    data["fpCount"] = len(built)
                    data["fpSource"] = "mcdu-page"
                    data["fpRoute"] = " ".join(str(lg["ident"]) for lg in built)
                    want = next(
                        (i for i, lg in enumerate(built) if lg["ident"].upper() == focus),
                        0,
                    )
                    self._plan_focus_idx = want
                    nlegs = len(built)
        if nlegs > 0:
            self._plan_focus_idx = max(0, min(nlegs - 1, int(self._plan_focus_idx)))
        data["fplnFocusIdx"] = int(self._plan_focus_idx)
        data["fplnScroll"] = int(self._plan_focus_idx)

    def _isis_edge_count(self, name: str, key: str, value: float) -> bool:
        """Rising edge on Fenix S_* click-counters (stick at last count; not 0/1)."""
        prev = getattr(self, key, None)
        setattr(self, key, value)
        if prev is None:
            return False
        try:
            return float(value) > float(prev) + 0.25
        except Exception:
            return False

    def _fill_isis_block(self, data: dict, lvars=None, aq=None) -> None:
        """Additive Fenix MIP ISFD / ISIS state for tools/isis_preview.html."""
        cache = getattr(self, "_lv_cache", {}) or {}

        def _c(name, default=0.0):
            if name in cache and cache[name] is not None:
                try:
                    return float(cache[name])
                except Exception:
                    pass
            if lvars is not None:
                try:
                    return float(self._lv(lvars, name))
                except Exception:
                    pass
            return float(default)

        def _c_present(name):
            return name in cache and cache[name] is not None

        # QNH: Fenix display value L:N_MIP_ISFD_BARO_HPA, else encoder E relative to 1013
        e_baro = _c("L:E_MIP_ISFD_BARO", 0.0)
        hpa = _c("L:N_MIP_ISFD_BARO_HPA", 0.0)
        n_baro = _c("L:N_MIP_ISFD_BARO", 0.0)
        isis_qnh = None
        if 800.0 <= hpa <= 1100.0:
            isis_qnh = hpa
        elif 800.0 <= n_baro <= 1100.0:
            isis_qnh = n_baro
        elif _c_present("L:E_MIP_ISFD_BARO") or abs(e_baro) > 0.01:
            isis_qnh = 1013.0 + e_baro
        if isis_qnh is None and aq is not None:
            for _kn in ("KOHLSMAN_SETTING_MB:2", "KOHLSMAN SETTING MB:2"):
                try:
                    k2 = float(self._get(aq, _kn) or 0)
                except Exception:
                    k2 = 0.0
                if k2 > 2000:
                    k2 /= 100.0
                if 800.0 <= k2 <= 1100.0:
                    isis_qnh = k2
                    break
        if isis_qnh is None:
            isis_qnh = float(data.get("qnh") or 1013.0)
        isis_qnh = max(800.0, min(1100.0, float(isis_qnh)))

        # STD latch (B_*) — S_MIP_ISFD_BARO_BUTTON is a click-counter, not a boolean
        baro_btn = _c("L:S_MIP_ISFD_BARO_BUTTON")
        baro_edge = self._isis_edge_count("L:S_MIP_ISFD_BARO_BUTTON", "_isis_baro_btn_cnt", baro_btn)
        bugs_open = bool(getattr(self, "_isis_bugs_sticky", False))
        if baro_edge and bugs_open:
            # BUGS page: the knob push selects the boxed value, it does not set STD.
            if not hasattr(self, "_isis_bug_on"):
                self._isis_bug_on = [False] * 6
            sel = int(getattr(self, "_isis_bug_sel", 5)) % 6
            if time.time() - float(getattr(self, "_isis_bug_sel_t", 0.0)) > 0.28:
                self._isis_bug_on[sel] = not self._isis_bug_on[sel]
                self._isis_bug_sel_t = time.time()
        elif baro_edge and not _c_present("L:B_MIP_ISFD_BARO_STD"):
            # fallback toggle if B_* missing/stuck. One press writes the counter twice.
            if time.time() - float(getattr(self, "_isis_std_t", 0.0)) > 0.28:
                self._isis_std_sticky = not bool(getattr(self, "_isis_std_sticky", False))
                self._isis_std_t = time.time()
        if _c_present("L:B_MIP_ISFD_BARO_STD"):
            isis_std = _c("L:B_MIP_ISFD_BARO_STD") > 0.5
            self._isis_std_sticky = isis_std
        else:
            isis_std = bool(getattr(self, "_isis_std_sticky", False))

        # LS latch — NEVER use S_MIP_ISFD_LS > 0.5 (counter sticks at 4/8/…)
        if _c_present("L:B_MIP_ISFD_LS"):
            isis_ls = _c("L:B_MIP_ISFD_LS") > 0.5
            self._isis_ls_sticky = isis_ls
        else:
            if self._isis_edge_count("L:S_MIP_ISFD_LS", "_isis_ls_cnt", _c("L:S_MIP_ISFD_LS")):
                if time.time() - float(getattr(self, "_isis_ls_t", 0.0)) > 0.28:
                    self._isis_ls_sticky = not bool(getattr(self, "_isis_ls_sticky", False))
                    self._isis_ls_t = time.time()
            isis_ls = bool(getattr(self, "_isis_ls_sticky", False))

        # BUGS menu — toggle on S_MIP_ISFD_BUGS click-counter edge (no reliable B_* latch)
        now_b = time.time()
        if _c_present("L:B_MIP_ISFD_BUGS") and _c("L:B_MIP_ISFD_BUGS") > 0.5:
            self._isis_bugs_sticky = True
        elif _c_present("L:B_MIP_ISIS_BUGS") and _c("L:B_MIP_ISIS_BUGS") > 0.5:
            self._isis_bugs_sticky = True
        if self._isis_edge_count("L:S_MIP_ISFD_BUGS", "_isis_bugs_cnt", _c("L:S_MIP_ISFD_BUGS")):
            # One physical press writes the counter twice ~100 ms apart.
            if now_b - float(getattr(self, "_isis_bugs_t", 0.0)) > 0.28:
                self._isis_bugs_sticky = not bool(getattr(self, "_isis_bugs_sticky", False))
                self._isis_bugs_t = now_b
                print("[isis] BUGS", "on" if self._isis_bugs_sticky else "off",
                      "S", _c("L:S_MIP_ISFD_BUGS"), "B", _c("L:B_MIP_ISFD_BUGS"), flush=True)
        isis_bugs = bool(getattr(self, "_isis_bugs_sticky", False))

        # PLUS / MINUS / RST — one physical press writes the counter twice.
        now = time.time()
        if not hasattr(self, "_isis_bug_val"):
            self._isis_bug_val = [0, 0, 0, 0, 0, 0]
            self._isis_bug_on = [False, False, False, False, False, False]
            self._isis_bug_sel = 5
        if self._isis_edge_count("L:S_MIP_ISFD_PLUS", "_isis_plus_cnt", _c("L:S_MIP_ISFD_PLUS")):
            self._isis_plus_until = now + 0.4
            if isis_bugs and now - float(getattr(self, "_isis_plus_t", 0.0)) > 0.28:
                # Top + button walks down the speed column. The other way jumped to ALT.
                self._isis_bug_sel = (int(self._isis_bug_sel) + 5) % 6
                self._isis_plus_t = now
        if self._isis_edge_count("L:S_MIP_ISFD_MINUS", "_isis_minus_cnt", _c("L:S_MIP_ISFD_MINUS")):
            self._isis_minus_until = now + 0.4
            if isis_bugs and now - float(getattr(self, "_isis_minus_t", 0.0)) > 0.28:
                self._isis_bug_sel = (int(self._isis_bug_sel) + 1) % 6
                self._isis_minus_t = now
        # Baro encoder steps the boxed bug while the setup page is open.
        e_prev = getattr(self, "_isis_e_prev", None)
        self._isis_e_prev = e_baro
        if isis_bugs and e_prev is not None:
            try:
                de = int(round(float(e_baro) - float(e_prev)))
            except (TypeError, ValueError):
                de = 0
            sel = int(self._isis_bug_sel) % 6
            if de and self._isis_bug_on[sel]:
                if sel >= 2:
                    step, lo, hi = 1, 30, 660
                else:
                    step, lo, hi = 100, 100, 50000
                cur = int(self._isis_bug_val[sel])
                if cur < lo:
                    cur = lo if de > 0 else cur
                else:
                    cur = max(lo, min(hi, cur + de * step))
                self._isis_bug_val[sel] = cur
        if self._isis_edge_count("L:S_MIP_ISFD_RST", "_isis_rst_cnt", _c("L:S_MIP_ISFD_RST")):
            self._isis_rst_until = now + 1.6
        plus = now < float(getattr(self, "_isis_plus_until", 0.0))
        minus = now < float(getattr(self, "_isis_minus_until", 0.0))
        rst = now < float(getattr(self, "_isis_rst_until", 0.0))

        # Brightness: Fenix emissive N_DISPLAY_BRIGHTNESS_STANDBY (0..1)
        bright = _c("L:N_DISPLAY_BRIGHTNESS_STANDBY", -1.0)
        if bright < 0.0:
            bright = _c("L:A_DISPLAY_BRIGHTNESS_STANDBY", -1.0)
        if bright < 0.0:
            bright = _c("L:N_DISPLAY_BRIGHTNESS_ISIS", -1.0)
        if bright < 0.0:
            try:
                bright = float(data.get("pfdBright") or 0.8)
            except Exception:
                bright = 0.8
        if bright > 1.5:
            bright = bright / 100.0
        bright = max(0.0, min(1.0, float(bright)))

        bugs = []
        for i in range(1, 5):
            bv = _c(f"L:N_MIP_ISFD_BUG{i}")
            if 30.0 <= bv <= 400.0:
                bugs.append(round(bv))
            else:
                mk = _c(f"L:N_STANDBY_ASI_MARKER_{i}")
                # markers default 0/12/24/36 — only treat as bugs when menu open & plausible spd
                if isis_bugs and 40.0 <= mk <= 400.0:
                    bugs.append(round(mk))

        block = {
            "qnh": round(isis_qnh, 0),
            "std": bool(isis_std),
            "ls": bool(isis_ls),
            "bugs": bool(isis_bugs),
            "bugSpeeds": bugs,
            "bugSel": int(getattr(self, "_isis_bug_sel", 5)) % 6,
            "bugVal": [int(v) for v in getattr(self, "_isis_bug_val", [0, 0, 0, 0, 0, 0])],
            "bugOn": [bool(v) for v in getattr(self, "_isis_bug_on", [False] * 6)],
            "brightness": round(bright, 3),
            "baroEnc": e_baro,
            "baroBtn": baro_btn,
            "plus": bool(plus),
            "minus": bool(minus),
            "rst": bool(rst),
            "pitch": float(data.get("pitch") or 0),
            "bank": float(data.get("bank") or 0),
            "ias": float(data.get("ias") or 0),
            "alt": _isis_indicated_alt(data, isis_qnh, bool(isis_std)),
            "locDev": float(data.get("locDev") or 0),
            "gsDev": float(data.get("gsDev") or 0),
            "hasLoc": bool(data.get("hasLoc")),
            "hasGs": bool(data.get("hasGs")),
            "acLive": bool(data.get("acLive")),
            "coldDark": bool(data.get("coldDark")),
            "extPwr": bool(data.get("extPwr")),
            "extPwrPb": bool(data.get("extPwrPb")),
        }
        data["isis"] = block
        data["isisQnh"] = block["qnh"]
        data["isisStd"] = block["std"]
        data["isisLs"] = block["ls"]
        data["isisBugs"] = block["bugs"]
        data["isisBrightness"] = block["brightness"]

    def _apply_ecam_keys(self, data: dict) -> None:
        """12 ECAM keys from the sim-frame stream. A click is a counter step."""
        cache = getattr(self, "_lv_cache", {}) or {}
        if not hasattr(self, "_ecam_s_prev"):
            self._ecam_s_prev = {}
        if not hasattr(self, "_last_ecam_page"):
            self._last_ecam_page = data.get("ecamPage") or "ELEC"
        emap = (
            ("L:S_ECAM_ENGINE", "ENG"), ("L:S_ECAM_BLEED", "BLEED"),
            ("L:S_ECAM_CAB_PRESS", "PRESS"), ("L:S_ECAM_ELEC", "ELEC"),
            ("L:S_ECAM_HYD", "HYD"), ("L:S_ECAM_FUEL", "FUEL"),
            ("L:S_ECAM_APU", "APU"), ("L:S_ECAM_COND", "COND"),
            ("L:S_ECAM_DOOR", "DOOR"), ("L:S_ECAM_WHEEL", "WHEEL"),
            ("L:S_ECAM_FCTL", "FCTL"), ("L:S_ECAM_STATUS", "STS"),
        )
        imap = (
            ("L:I_ECAM_ENGINE", "ENG"), ("L:I_ECAM_BLEED", "BLEED"),
            ("L:I_ECAM_CAB_PRESS", "PRESS"), ("L:I_ECAM_ELEC", "ELEC"),
            ("L:I_ECAM_HYD", "HYD"), ("L:I_ECAM_FUEL", "FUEL"),
            ("L:I_ECAM_APU", "APU"), ("L:I_ECAM_COND", "COND"),
            ("L:I_ECAM_DOOR", "DOOR"), ("L:I_ECAM_WHEEL", "WHEEL"),
            ("L:I_ECAM_FCTL", "FCTL"), ("L:I_ECAM_STATUS", "STS"),
        )
        hit = None
        clicked = False
        # The cockpit click is one sim frame. The cache is already 0 again by the
        # time this loop reads it, so the stream latch is the press.
        for ln, pg in emap:
            if self._take_pulse(ln):
                hit = pg
                clicked = True
                break
        if not getattr(self, "_ecam_stream_seeded", False):
            for ln, _pg in emap + (("L:S_ECAM_ALL", ""), ("L:S_ECAM_CLR", "")):
                if cache.get(ln) is not None:
                    self._ecam_s_prev[ln] = float(cache[ln])
            self._ecam_stream_seeded = True
        else:
            for ln, pg in emap:
                if cache.get(ln) is None:
                    continue
                cur = float(cache[ln])
                prev = float(self._ecam_s_prev.get(ln, cur))
                self._ecam_s_prev[ln] = cur
                if cur > prev + 0.25:
                    hit = pg
                    clicked = True
        lit = []
        for ln, pg in imap:
            if cache.get(ln) is not None and float(cache[ln]) > 0.5:
                lit.append(pg)
        # A click wins at once and stays. The old key's lamp is still lit for a
        # moment; following it bounced PRESS back to BLEED and made F/CTL flicker.
        now_ecam = time.time()
        if clicked:
            self._ecam_manual_until = now_ecam + 1.5
            self._ecam_all_latched = False
            self._ecam_lamp = hit
            self._ecam_lamp_n = 99
        elif now_ecam < float(getattr(self, "_ecam_manual_until", 0.0)):
            hit = None
        elif len(lit) == 1:
            if lit[0] == getattr(self, "_ecam_lamp", None):
                self._ecam_lamp_n = int(getattr(self, "_ecam_lamp_n", 0)) + 1
            else:
                self._ecam_lamp = lit[0]
                self._ecam_lamp_n = 1
            if self._ecam_lamp_n >= 6:
                hit = lit[0]
        if hit and hit != self._last_ecam_page:
            print("[ecam] page", self._last_ecam_page, "->", hit, "lit", lit, flush=True)
            self._last_ecam_page = hit
            self._ecam_manual_until = time.time() + 3.0
            self._ecam_all_latched = False
        # Fenix automatic SD pages do not light a button.
        # APU while it is starting, ENG while an engine is cranking.
        # WHEEL is not forced: idle N2 left that page stuck on the next flight.
        if (
            not hit and not lit
            and time.time() > float(getattr(self, "_ecam_manual_until", 0.0))
            and bool(data.get("onGround", True))
        ):
            apu_n = float(data.get("apuN") or cache.get("L:N_APU_N") or 0)
            n2a = float(data.get("n2_1") or 0)
            n2b = float(data.get("n2_2") or 0)
            m1 = bool(data.get("eng1Master")) or float(cache.get("L:S_ENG_MASTER_1") or 0) > 0.5
            m2 = bool(data.get("eng2Master")) or float(cache.get("L:S_ENG_MASTER_2") or 0) > 0.5
            phase = None
            if 2.0 < apu_n < 95.0:
                phase = "APU"
            elif (m1 and 8.0 < n2a < 56.0) or (m2 and 8.0 < n2b < 56.0):
                phase = "ENG"
            elif getattr(self, "_ecam_phase", None) == "APU" and apu_n >= 95.0:
                phase = "DOOR"
            prev_phase = getattr(self, "_ecam_phase", None)
            if phase and phase != self._last_ecam_page:
                if not prev_phase:
                    self._ecam_before_phase = self._last_ecam_page
                print("[ecam] page", self._last_ecam_page, "->", phase, "phase", flush=True)
                self._last_ecam_page = phase
            elif (
                not phase and prev_phase
                and self._last_ecam_page == prev_phase
            ):
                back = getattr(self, "_ecam_before_phase", None) or "DOOR"
                if back == "WHEEL":
                    back = "DOOR"
                print("[ecam] page", self._last_ecam_page, "->", back, "phase end", flush=True)
                self._last_ecam_page = back
            self._ecam_phase = phase
        # No system lamp: Fenix puts the SD on the flight-phase page. In the climb that is CRUISE.
        on_gnd_sd = bool(data.get("onGround", True))
        if (
            not hit and not lit and not on_gnd_sd
            and float(data.get("alt") or 0) > 1500.0
            and time.time() > float(getattr(self, "_ecam_manual_until", 0.0))
            and self._last_ecam_page != "CRUISE"
        ):
            print("[ecam] page", self._last_ecam_page, "-> CRUISE (no lamp, airborne)", flush=True)
            self._last_ecam_page = "CRUISE"
        if cache.get("L:S_ECAM_ALL") is not None:
            cur = float(cache["L:S_ECAM_ALL"])
            prev = float(self._ecam_s_prev.get("L:S_ECAM_ALL", cur))
            self._ecam_s_prev["L:S_ECAM_ALL"] = cur
            if cur > prev + 0.25:
                self._ecam_all_latched = True
                self._ecam_all_until = time.time() + 24.0
        if cache.get("L:S_ECAM_CLR") is not None:
            cur = float(cache["L:S_ECAM_CLR"])
            prev = float(self._ecam_s_prev.get("L:S_ECAM_CLR", cur))
            self._ecam_s_prev["L:S_ECAM_CLR"] = cur
            if cur > prev + 0.25:
                self._ecam_all_latched = False
        if getattr(self, "_ecam_all_latched", False) and time.time() > float(getattr(self, "_ecam_all_until", 0)):
            self._ecam_all_latched = False
        data["ecamPage"] = self._last_ecam_page
        data["ecamAll"] = bool(getattr(self, "_ecam_all_latched", False))

    def _fill_sd_status(self, data: dict) -> None:
        """Lower ECAM STS: Fenix/FWC status line codes, else the live warning lines."""
        cache = getattr(self, "_lv_cache", {}) or {}

        def _codes(side: str) -> list[int]:
            out = []
            seen = False
            for i in range(1, 19):
                v = cache.get(f"L:A32NX_STATUS_{side}_LINE_{i}")
                if v is None:
                    out.append(0)
                    continue
                seen = True
                try:
                    out.append(int(round(float(v))))
                except (TypeError, ValueError):
                    out.append(0)
            return out if seen else []

        left_codes = _codes("LEFT")
        right_codes = _codes("RIGHT")
        if any(left_codes) or any(right_codes):
            left_rows = _format_ewd_codes(left_codes, "amber", limit=18)
            right_rows = _format_ewd_codes(right_codes, "amber", limit=18)
            left_txt = [r for r in left_rows if str(r.get("text") or "").strip()]
            only_normal = len(left_txt) == 1 and left_txt[0]["text"].strip() == "NORMAL"
            data["sdStatus"] = [] if only_normal else [
                r for r in left_txt if r["text"].strip() != "NORMAL"
            ]
            data["sdInop"] = [
                r for r in right_rows if str(r.get("text") or "").strip() not in ("", "——", "-")
            ]
            sig = (tuple(left_codes), tuple(right_codes))
            if sig != getattr(self, "_sts_sig", None):
                self._sts_sig = sig
                print("[sts] left", [c for c in left_codes if c],
                      "right", [c for c in right_codes if c], flush=True)
            return
        lines = []
        for row in (data.get("ewdLeft") or []):
            text = str((row or {}).get("text") or "").strip()
            if text and text not in lines:
                lines.append({"text": text, "color": (row or {}).get("color") or "amber"})
        for text in (data.get("ecamWarnings") or []):
            text = str(text or "").strip()
            if text and text not in [r["text"] for r in lines]:
                lines.append({"text": text, "color": "amber"})
        inop = []
        doors = data.get("doors") if isinstance(data.get("doors"), dict) else {}
        for key, label in (
            ("1L", "DOOR 1L"), ("1R", "DOOR 1R"),
            ("2L", "DOOR 2L"), ("2R", "DOOR 2R"),
            ("cargoFwd", "CARGO FWD"), ("cargoAft", "CARGO AFT"), ("bulk", "CARGO BULK"),
        ):
            door = doors.get(key) or {}
            if door.get("open"):
                inop.append({"text": label, "color": "amber"})
        data["sdStatus"] = lines[:8]
        data["sdInop"] = inop[:8]

    def _apply_fenix_ewd_lines(self, data: dict) -> None:
        """Replace a side only when Fenix/FWC actually published line codes."""
        cache = getattr(self, "_lv_cache", {}) or {}
        left = _read_ewd_codes(cache, "LEFT")
        right = _read_ewd_codes(cache, "RIGHT")
        if left:
            data["ewdLeft"] = _format_ewd_codes(left, "amber")
            data["ecamWarnings"] = [r["text"] for r in data["ewdLeft"]]
        if right:
            data["ewdRight"] = _format_ewd_codes(right, "green")
        if not getattr(self, "_ewd_sample_done", False):
            if not hasattr(self, "_ewd_sample_t"):
                self._ewd_sample_t = time.time() + 4.0
            elif time.time() >= self._ewd_sample_t:
                self._ewd_sample_done = True
                sample = {
                    k: cache.get(k)
                    for k in cache
                    if "LOWER_" in k and "LINE_" in k
                }
                nz = {k: v for k, v in sample.items() if v}
                print("[ewd] live line codes", nz or "none yet", flush=True)

    def _paint_efb_doors(self, doors: dict) -> None:
        """Fenix EFB is the door the pilot opened. 0 armed, 1 disarmed, 2 open."""
        raw = getattr(self, "_fenix_doors", None) or {}
        if not raw or not isinstance(doors, dict):
            return

        def cabin(name):
            v = raw.get(name)
            if v is None or v == "":
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        def cargo(name):
            v = raw.get(name)
            if isinstance(v, bool):
                return v
            if v is None or v == "":
                return None
            return str(v).lower() in ("1", "true")

        for key, ref in (("1L", "doors.control.d1l"), ("1R", "doors.control.d1r"),
                         ("2L", "doors.control.d2l"), ("2R", "doors.control.d2r")):
            st = cabin(ref)
            row = doors.get(key)
            if st is None or not isinstance(row, dict):
                continue
            # 2 is open. A door the sim already shows open stays open.
            row["open"] = (st == 2) or bool(row.get("open"))
            row["slide"] = (st == 0) and not row["open"]
        for key, ref in (("cargoFwd", "doors.cargo.forward"),
                         ("cargoAft", "doors.cargo.aft"),
                         ("bulk", "doors.cargo.bulk")):
            opened = cargo(ref)
            row = doors.get(key)
            if opened is None or not isinstance(row, dict):
                continue
            row["open"] = bool(opened) or bool(row.get("open"))

    def _fenix_engine_worker(self) -> None:
        """Keep the indicated EPR / FF / oil that the Fenix glass is showing."""
        tick = 0
        while not self._stop.is_set():
            try:
                got = _fenix_gql_refs(_FENIX_ENG_REFS, timeout=0.35)
                if got:
                    self._fenix_eng = got
            except Exception:
                pass
            tick += 1
            if tick % 4 == 0:
                try:
                    doors = _fenix_gql_refs(_FENIX_DOOR_REFS, timeout=0.35)
                    if doors:
                        self._fenix_doors = doors
                except Exception:
                    pass
            self._stop.wait(0.04)

    def _fenix_press_worker(self) -> None:
        """Read-only vent-switch positions for the CAB PRESS inlet and outlet needles."""
        while not self._stop.is_set():
            try:
                pass
            except Exception:
                pass
            self._stop.wait(0.5)

    def _fenix_bleed_worker(self) -> None:
        """Read-only subscribe for the four indicated BLEED numbers."""
        while not self._stop.is_set():
            sock = None
            try:
                sock = socket.create_connection(("127.0.0.1", 18083), 2.0)
                sock.settimeout(2.0)
                headers = b"".join([
                    _h2_lit(":method", "POST"),
                    _h2_lit(":scheme", "http"),
                    _h2_lit(":path", "/ProsimRemoting.GrpcAircraftDataSource/Subscribe"),
                    _h2_lit(":authority", "127.0.0.1:18083"),
                    _h2_lit("content-type", "application/grpc"),
                    _h2_lit("te", "trailers"),
                ])
                sock.sendall(
                    b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
                    + _h2_frame(4, 0, 0, struct.pack(">HI", 4, 16_000_000))
                    + _h2_frame(8, 0, 0, struct.pack(">I", 16_000_000))
                    + _h2_frame(1, 4, 1, headers)
                    + _h2_frame(8, 0, 1, struct.pack(">I", 16_000_000))
                    + _h2_frame(0, 1, 1, b"\x00\x00\x00\x00\x00")
                )
                buf = b""
                grpc = b""
                silent = 0
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        silent += 1
                        # Stay on the stream. One quiet moment must not drop the ELEC values.
                        if silent >= 8:
                            break
                        continue
                    silent = 0
                    if not chunk:
                        break
                    buf += chunk
                    while len(buf) >= 9:
                        ln = int.from_bytes(buf[0:3], "big")
                        if ln > 2_000_000:
                            buf = b""
                            break
                        if len(buf) < 9 + ln:
                            break
                        ftype, flags = buf[3], buf[4]
                        payload = buf[9:9 + ln]
                        buf = buf[9 + ln:]
                        if ftype == 4 and not (flags & 1):
                            sock.sendall(_h2_frame(4, 1, 0, b""))
                        elif ftype == 6:
                            sock.sendall(_h2_frame(6, 1, 0, payload))
                        elif ftype == 7:
                            raise ConnectionError("goaway")
                        elif ftype == 0 and payload:
                            credit = struct.pack(">I", len(payload))
                            sock.sendall(_h2_frame(8, 0, 0, credit) + _h2_frame(8, 0, 1, credit))
                            grpc += payload
                            while len(grpc) >= 5:
                                mlen = int.from_bytes(grpc[1:5], "big")
                                if mlen <= 0 or mlen > 500_000:
                                    grpc = b""
                                    break
                                if len(grpc) < 5 + mlen:
                                    break
                                msg = grpc[5:5 + mlen]
                                grpc = grpc[5 + mlen:]
                                ewd = _fenix_ewd_from_msg(msg)
                                if ewd:
                                    prev = getattr(self, "_fenix_ewd", None) or {}
                                    # A TAT-only packet must not wipe the message page.
                                    if not ewd.get("sawLeft") and not ewd.get("sawRight"):
                                        ewd["left"] = list(prev.get("left") or [])
                                        ewd["right"] = list(prev.get("right") or [])
                                        ewd["sawLeft"] = bool(prev.get("sawLeft"))
                                        ewd["sawRight"] = bool(prev.get("sawRight"))
                                        ewd["ts"] = float(prev.get("ts") or ewd["ts"])
                                    else:
                                        # A packet that updates one column keeps the other column.
                                        if not ewd.get("sawLeft"):
                                            ewd["left"] = list(prev.get("left") or [])
                                        if not ewd.get("sawRight"):
                                            ewd["right"] = list(prev.get("right") or [])
                                        sig = (
                                            tuple(r.get("text") or "" for r in ewd["left"]),
                                            tuple(r.get("text") or "" for r in ewd["right"]),
                                        )
                                        held = getattr(self, "_ewd_sig_hold", None)
                                        has_prev = bool(prev.get("left") or prev.get("right"))
                                        now_sig = time.time()

                                        def _ir_bits(rows):
                                            return tuple(
                                                str(r.get("text") or "")
                                                for r in (rows or [])
                                                if "IR IN ALIGN" in str(r.get("text") or "")
                                                or "IR NOT ALIGNED" in str(r.get("text") or "")
                                            )

                                        # The IR line must appear with Fenix. The rest of a
                                        # burst still waits so the other messages do not flicker.
                                        ir_changed = (
                                            _ir_bits(ewd["left"]) != _ir_bits(prev.get("left"))
                                            or _ir_bits(ewd["right"]) != _ir_bits(prev.get("right"))
                                        )
                                        if sig == held or not has_prev or ir_changed:
                                            self._ewd_sig_hold = sig
                                            self._ewd_sig_pending = sig
                                            self._ewd_sig_since = now_sig
                                        elif sig == getattr(self, "_ewd_sig_pending", None) and (
                                            now_sig - float(getattr(self, "_ewd_sig_since", now_sig))
                                        ) >= 0.45:
                                            self._ewd_sig_hold = sig
                                        else:
                                            if sig != getattr(self, "_ewd_sig_pending", None):
                                                self._ewd_sig_pending = sig
                                                self._ewd_sig_since = now_sig
                                            ewd["left"] = list(prev.get("left") or [])
                                            ewd["right"] = list(prev.get("right") or [])
                                            ewd["ts"] = float(prev.get("ts") or now_sig)
                                    self._fenix_ewd = ewd
                                got = _bleed_from_grpc(msg)
                                if not got:
                                    continue
                                cur = dict(getattr(self, "_fenix_bleed", {}) or {})
                                cur.update(got)
                                self._fenix_bleed = cur
                                n = getattr(self, "_bleed_n", 0) + 1
                                self._bleed_n = n
                                sig = (
                                    cur.get("deltaP"), cur.get("cabVs"), cur.get("cabAlt"),
                                    cur.get("ofv"), cur.get("inletValve"), cur.get("outletValve"),
                                )
                                if sig != getattr(self, "_bleed_sig", None) or n % 40 == 0:
                                    self._bleed_sig = sig
                                    print("[bleed] press", n, sig, flush=True)
            except Exception:
                pass
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            self._stop.wait(1.0)

    def _fenix_fuel_used_step(self, side: int) -> int:
        """Fenix ENGINE F.USED in kg, stepped by 10. 0 until the simvar answers."""
        reqs = getattr(self, "_fuel_used_req", None)
        if not reqs or side not in (1, 2):
            return 0
        try:
            v = reqs[side - 1].value
        except Exception:
            return 0
        hold = int(getattr(self, "_fuel_used_hold", (0, 0))[side - 1])
        if v is None:
            return hold
        try:
            kg = float(v)
        except (TypeError, ValueError):
            return hold
        if kg < 0:
            return hold
        stepped = int(round(kg / 10.0) * 10)
        prev = list(getattr(self, "_fuel_used_hold", (0, 0)))
        prev[side - 1] = stepped
        self._fuel_used_hold = (prev[0], prev[1])
        return stepped

    def _apply_fenix_engine(self, data: dict) -> None:
        """Overwrite SimVar EPR/FF/oil with the Fenix indicated values when they exist."""
        # Real per-engine counter. Runs even when the GraphQL cache is empty.
        for side in (1, 2):
            data[f"fuelUsed{side}"] = self._fenix_fuel_used_step(side)
        bleed = getattr(self, "_fenix_bleed", None) or {}
        for key in (
            "packTemp1", "packTemp2", "compTemp1", "compTemp2",
            "bleedPsi1", "bleedPsi2", "precooler1", "precooler2",
            "deltaP", "cabVs", "cabAlt", "ldgElev", "ofv", "pressSys",
            "inletValve", "outletValve",
            "bat1V", "bat2V", "bat1A", "bat2A",
            "tr1V", "tr1A", "tr2V", "tr2A",
            "gen1Pct", "gen1V", "gen1Hz", "gen2Pct", "gen2V", "gen2Hz",
            "idg1C", "idg2C", "gen1Indic", "gen2Indic",
            "extBusV", "extBusHz",
            "hydGPsi", "hydBPsi", "hydYPsi",
            "hydGQty", "hydBQty", "hydYQty",
            "hydGOn", "hydBOn", "hydYOn",
            "fuelLo", "fuelLi", "fuelC", "fuelRi", "fuelRo",
            "fuelUsedInd1", "fuelUsedInd2", "fuelTempL", "fuelTempR",
            "fuelPumpL1", "fuelPumpL2", "fuelPumpC1", "fuelPumpC2",
            "fuelPumpR1", "fuelPumpR2", "fuelXferL", "fuelXferR", "fuelFobInd",
            "condCab1", "condCab2", "condCab3",
            "condDuct1", "condDuct2", "condDuct3",
            "condVlv1", "condVlv2", "condVlv3",
            "condAftCab", "condAftDuct",
            "oxyPsi",
            "wheelT1", "wheelT2", "wheelT3", "wheelT4",
            "wheelPnL", "wheelPnR",
            "wheelP1", "wheelP2", "wheelP3", "wheelP4",
        ):
            if bleed.get(key) is not None:
                data[key] = bleed[key]
        g = getattr(self, "_fenix_eng", None) or {}
        if not g:
            return

        def num(key):
            v = g.get(key)
            if isinstance(v, bool) or v is None or v == "":
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        epr1 = num("aircraft.engines.1.epr")
        epr2 = num("aircraft.engines.2.epr")
        if epr1 is not None and epr1 > 0.8:
            data["epr_1"] = epr1
        if epr2 is not None and epr2 > 0.8:
            data["epr_2"] = epr2
        ff1 = num("aircraft.engines.1.ff.kg")
        ff2 = num("aircraft.engines.2.ff.kg")
        # Fenix EWD shows FF in 10 kg/h steps.
        if ff1 is not None and ff1 >= 0:
            data["ff_1"] = int(ff1 // 10) * 10
        if ff2 is not None and ff2 >= 0:
            data["ff_2"] = int(ff2 // 10) * 10
        n1a = num("aircraft.engines.1.n1")
        n1b = num("aircraft.engines.2.n1")
        n2a = num("aircraft.engines.1.n2")
        n2b = num("aircraft.engines.2.n2")
        # 0 is a stopped engine. Skipping small values left the SimVar residual on the EWD.
        if n1a is not None and n1a >= 0:
            data["n1_1"] = self._pct(n1a)
        if n1b is not None and n1b >= 0:
            data["n1_2"] = self._pct(n1b)
        if n2a is not None and n2a >= 0:
            data["n2_1"] = self._pct(n2a)
        if n2b is not None and n2b >= 0:
            data["n2_2"] = self._pct(n2b)
        egt1 = num("aircraft.engines.1.egt")
        egt2 = num("aircraft.engines.2.egt")
        if egt1 is not None and egt1 > 0:
            data["egt_1"] = round(egt1)
        if egt2 is not None and egt2 > 0:
            data["egt_2"] = round(egt2)
        for side in ("1", "2"):
            psi = num(f"aircraft.engines.{side}.oil.pressure")
            qt = num(f"aircraft.engines.{side}.oil.quantity")
            temp = num(f"aircraft.engines.{side}.oil.temperature")
            vib = num(f"aircraft.engines.{side}.vib")
            if psi is not None and psi > 0:
                data[f"oilPsi{side}"] = int(psi + 0.5)
            if qt is not None and qt > 0:
                data[f"oilQt{side}"] = int(qt * 10 + 0.5) / 10.0
            if temp is not None and -40.0 <= temp <= 220.0:
                data[f"oilC{side}"] = round(temp)
            if vib is not None and vib >= 0:
                data[f"vibN1_{side}"] = round(vib, 1)
            used = num(f"aircraft.engines.{side}.fuel.used.kg")
            if used is None:
                used = num(f"aircraft.engines.{side}.fuelUsed.kg")
            if used is not None and used > 0 and not data.get(f"fuelUsed{side}"):
                data[f"fuelUsed{side}"] = int(round(float(used) / 10.0) * 10)
            fav = num(f"aircraft.pneumatic.bleed_{side}.fav")
            if fav is not None:
                data[f"fanAir{side}"] = max(0.0, min(1.0, fav))
        for key in (
            "aircraft.engines.1.eprLimit",
            "aircraft.engines.2.eprLimit",
            "aircraft.engines.limits.epr",
            "aircraft.engines.limits.toga.epr",
        ):
            lim = num(key)
            if lim is not None and lim > 1.0:
                data["eprTarget"] = lim
                break

    def _lvar_rise(self, name: str) -> bool:
        """True once when a momentary Fenix button goes up."""
        cur = float(self._lv(None, name) or 0)
        prevs = getattr(self, "_lvar_rise_prev", None)
        if not isinstance(prevs, dict):
            prevs = {}
            self._lvar_rise_prev = prevs
        prev = float(prevs.get(name, cur))
        prevs[name] = cur
        return cur > prev + 0.25

    def _note_du_power(self, powered: bool, engines_up: bool) -> None:
        """Fenix runs the display self-test when the glass comes up from dark.

        The first sample after a server start only remembers the state.
        The next rise from dark starts the test on that same sample.
        Engines already running must not start a test.
        """
        lv = getattr(self, "_lv_cache", None) or {}
        if "L:I_OH_ELEC_EXT_PWR_L" not in lv and "L:I_DU_PFD_CPT" not in lv and "L:B_EWD_ON" not in lv:
            return
        powered = bool(powered) or bool(engines_up)
        now = time.time()
        lamp_known = (
            "L:I_OH_ELEC_EXT_PWR_L" in lv
            or "L:I_OH_ELEC_EXT_PWR_U" in lv
            or "L:S_OH_ELEC_EXT_PWR" in lv
        )
        # A missing lamp is not "off". Opening the Main must not look like a power-up.
        if not lamp_known and not powered:
            return
        if not getattr(self, "_du_state_known", False):
            self._du_state_known = True
            self._du_powered_prev = powered
            self._du_dark_since = None if powered else now
            return
        if powered:
            dark_since = getattr(self, "_du_dark_since", None)
            prev = bool(self._du_powered_prev)
            self._du_powered_prev = True
            self._du_dark_since = None
            if prev or engines_up or dark_since is None or (now - float(dark_since)) < 2.0:
                return
            self._self_test_token = int(getattr(self, "_self_test_token", 0)) + 1
            print("[du] self-test", self._self_test_token, flush=True)
            return
        self._du_powered_prev = False
        if getattr(self, "_du_dark_since", None) is None:
            self._du_dark_since = now

    def _take_pulse(self, *names: str) -> bool:
        """True if the sim-frame stream saw this button rise since the last take."""
        pulses = getattr(self, "_btn_pulses", None)
        if not isinstance(pulses, dict):
            return False
        hit = False
        for name in names:
            if pulses.get(name):
                pulses[name] = False
                hit = True
        return hit

    def _fill_ewd_buffers(self, data: dict, align_minutes: int = 0, aligning: bool = False) -> None:
        """Build 1:1 Upper ECAM left/right lines from Fenix LVar/flags (no invented mid-align)."""
        left: list[dict] = []
        right: list[dict] = []
        if self._lv(None, "L:S_MIP_PARKING_BRAKE") > 0.5:
            data["parkBrk"] = True
        on_gnd = bool(data.get("onGround", True))
        eng_run = float(data.get("n1_1") or 0) > 18 or float(data.get("n2_1") or 0) > 20
        # T.O CONFIG counts up on press and release. Fenix keeps this list on the left.
        # CLR does not remove it; it stays while the engines are running on the ground.
        if not hasattr(self, "_to_memo_hold"):
            self._to_memo_hold = False
        to_edge = self._take_pulse("L:S_ECAM_TO") or self._lvar_rise("L:S_ECAM_TO")
        if to_edge or self._lv(None, "L:S_ECAM_TO") > 0.5 or bool(data.get("toConfig")):
            self._to_memo_hold = True
        # The two ECAM CLR keys are S_ECAM_CLR_LEFT and S_ECAM_CLR_RIGHT.
        clr_edge = self._take_pulse("L:S_ECAM_CLR_LEFT", "L:S_ECAM_CLR_RIGHT", "L:S_ECAM_CLR") or (
            self._lvar_rise("L:S_ECAM_CLR_LEFT")
            or self._lvar_rise("L:S_ECAM_CLR_RIGHT")
            or self._lvar_rise("L:S_ECAM_CLR")
        )
        if self._take_pulse("L:S_ECAM_RCL") or self._lvar_rise("L:S_ECAM_RCL"):
            self._ewd_cleared = set()
        if not (on_gnd and eng_run):
            self._to_memo_hold = False
        to_test = bool(getattr(self, "_to_memo_hold", False))
        # Takeoff thrust replaces the T.O CONFIG list with the inhibit phase.
        n1_max = max(float(data.get("n1_1") or 0), float(data.get("n1_2") or 0))
        epr_max = max(float(data.get("epr_1") or 0), float(data.get("epr_2") or 0))
        to_thrust = bool(on_gnd and eng_run and (n1_max >= 70.0 or epr_max >= 1.25))
        if to_thrust:
            # Takeoff thrust ends the T.O CONFIG list. It stays off until the next press.
            self._to_memo_hold = False
            to_test = False
            data["toInhibit"] = True
            data["ignition"] = True
            self._to_inhibit_latch = True
        elif getattr(self, "_to_inhibit_latch", False):
            # FWC keeps T.O INHIBIT after liftoff until the radio altitude passes 1500 ft.
            if float(data.get("radioAlt") or 0) > 1500.0 or not eng_run:
                self._to_inhibit_latch = False
            else:
                data["toInhibit"] = True
                data["ignition"] = True
        elif (
            not on_gnd and eng_run
            and 0 < float(data.get("radioAlt") or 0) <= 1500.0
            and float(data.get("vs") or 0) > 300.0
            and (n1_max >= 70.0 or float(data.get("ias") or 0) > 80.0)
        ):
            self._to_inhibit_latch = True
            data["toInhibit"] = True
            data["ignition"] = True
        # Landing inhibit is the radio-height phase below 800 ft, gear down.
        # A descent must not reuse the takeoff latch.
        _ra_ldg = float(data.get("radioAlt") or 0)
        if (
            not on_gnd and eng_run and not data.get("toInhibit")
            and 0 < _ra_ldg <= 800.0
            and (bool(data.get("gearDown")) or float(data.get("flaps") or 0) >= 3.0)
        ):
            data["ldgInhibit"] = True

        # LEFT — one CLR press clears the top warning, the same way the Fenix E/WD does.
        groups: list[tuple[str, list[dict]]] = []

        def _grp(gid: str, rows: list[dict]) -> None:
            if rows:
                groups.append((gid, rows))

        if to_test:
            _bc = getattr(self, "_lv_cache", {}) or {}
            if _bc.get("L:S_FC_FLAPS") is not None:
                data["flapsHandle"] = int(round(float(_bc["L:S_FC_FLAPS"])))
            def _lit(*names: str) -> bool:
                return any(float(_bc.get(n) or 0) > 0.5 for n in names)
            lo_on = _lit("L:I_MIP_AUTOBRAKE_LO_U", "L:I_MIP_AUTOBRAKE_LO_L")
            med_on = _lit("L:I_MIP_AUTOBRAKE_MED_U", "L:I_MIP_AUTOBRAKE_MED_L")
            max_on = _lit("L:I_MIP_AUTOBRAKE_MAX_U", "L:I_MIP_AUTOBRAKE_MAX_L")
            if max_on:
                data["autoBrk"] = "MAX"
            elif med_on:
                data["autoBrk"] = "MED"
            elif lo_on:
                data["autoBrk"] = "LO"
            if float(_bc.get("L:A_FC_SPEEDBRAKE") or 0) >= 0.5:
                data["splrsArm"] = True
            signs_on = self._lv(None, "L:S_OH_SIGNS") >= 0.5
            # Fenix keeps this line green while LO and MED are not selected.
            abrk_max = not (lo_on or med_on)
            flaps_to = 1 <= int(data.get("flapsHandle") or data.get("flaps") or 0) <= 3
            splr = bool(data.get("splrsArm"))
            left.append({"text": "T.O AUTO BRK.....MAX", "color": "green" if abrk_max else "cyan", "underline": True})
            left.append({"text": "SIGNS ON", "color": "green" if signs_on else "cyan"})
            left.append({"text": "CABIN........CHECK", "color": "green" if data.get("cabinReady") else "cyan"})
            left.append({"text": "SPLRS ARM", "color": "green" if splr else "cyan"})
            left.append({"text": "FLAPS.........T.O", "color": "green" if flaps_to else "cyan"})
            left.append({"text": "T.O CONFIG..TEST", "color": "green"})
        if aligning:
            # The line stays for the whole alignment. Attitude is already up after a minute.
            if eng_run:
                left.append({"text": "IR NOT ALIGNED", "color": "amber"})
            elif align_minutes > 7:
                left.append({"text": "IR IN ALIGN > 7 MN", "color": "green"})
            elif align_minutes > 0:
                left.append({"text": f"IR IN ALIGN {int(align_minutes)} MN", "color": "green"})
            else:
                left.append({"text": "IR IN ALIGN", "color": "green"})
        # Climb only: levers below the CL detent. At level flight Fenix drops this warning.
        tla_max = max(float(data.get("tla1") or 0), float(data.get("tla2") or 0))
        if (not on_gnd) and float(data.get("vs") or 0) > 400.0 and 8.0 < tla_max < 42.0 and n1_max > 40.0:
            _grp("athr-lim", [
                {"text": "AUTO FLT A/THR LIMITED", "color": "amber", "underline": True},
                {"text": "-THR LEVERS......MOVE", "color": "cyan"},
            ])
        if not to_test and data.get("pack1Off"):
            _grp("pack1", [{"text": "PACK 1 OFF", "color": "amber"}])
        if not to_test and data.get("pack2Off"):
            _grp("pack2", [{"text": "PACK 2 OFF", "color": "amber"}])
        # Fenix FWC takeoff config, only while the engines are actually running on the ground.
        flaps_idx = int(data.get("flapsHandle") or data.get("flaps") or 0)
        to_flaps = 1 <= flaps_idx <= 3
        if not on_gnd and float(data.get("radioAlt") or 0) > 80.0:
            self._airborne_once = True
        parked_after = bool(
            getattr(self, "_airborne_once", False)
            and on_gnd
            and float(data.get("gs") or 0) < 20.0
            and n1_max < 40.0
        )
        if not to_test and not to_thrust and on_gnd and eng_run and not to_flaps and not parked_after:
            _grp("cfg-slats", [
                {"text": "CONFIG", "color": "red", "underline": True},
                {"text": "SLATS NOT IN T.O CONFIG", "color": "red", "indent": True},
            ])
            _grp("cfg-flaps", [
                {"text": "CONFIG", "color": "red", "underline": True},
                {"text": "FLAPS NOT IN T.O CONFIG", "color": "red", "indent": True},
            ])
        if not to_test and not to_thrust and on_gnd and eng_run and data.get("parkBrk") and not parked_after:
            _grp("cfg-park", [{"text": "CONFIG PARK BRK ON", "color": "red", "underline": True}])
        if not to_test and not to_thrust and on_gnd and eng_run and not data.get("athr") and not parked_after and not data.get("parkBrk"):
            _grp("athr", [{"text": "AUTO FLT A/THR OFF", "color": "amber", "underline": True}])
        v1 = float(data.get("v1") or 0)
        vr = float(data.get("vr") or 0)
        v2 = float(data.get("v2") or 0)
        if not parked_after and (not to_test or to_thrust) and on_gnd and (v1 < 80 or vr < 80 or v2 < 80) and (
            data.get("toMemo") or n1_max > 50.0
        ):
            _grp("to-speeds", [{"text": "T.O SPEEDS NOT INSERTED", "color": "amber", "underline": True}])
        # Door stays on the left, under the warnings, including with the engines running.
        if not to_test and (
            data.get("doorFwdL") or data.get("doorFwdR") or data.get("doorAftL") or data.get("doorAftR")
            or data.get("doorCargoFwd") or data.get("doorCargoAft") or data.get("doorBulk")
        ):
            door_rows = [{"text": "DOOR", "color": "amber", "underline": True}]
            if data.get("doorFwdL"):
                door_rows.append({"text": "DOOR L FWD CABIN", "color": "amber", "indent": True})
            if data.get("doorFwdR"):
                door_rows.append({"text": "DOOR R FWD CABIN", "color": "amber", "indent": True})
            if data.get("doorAftL"):
                door_rows.append({"text": "DOOR L AFT CABIN", "color": "amber", "indent": True})
            if data.get("doorAftR"):
                door_rows.append({"text": "DOOR R AFT CABIN", "color": "amber", "indent": True})
            if data.get("doorCargoFwd"):
                door_rows.append({"text": "DOOR FWD CARGO", "color": "amber", "indent": True})
            if data.get("doorCargoAft"):
                door_rows.append({"text": "DOOR AFT CARGO", "color": "amber", "indent": True})
            if data.get("doorBulk"):
                door_rows.append({"text": "DOOR BULK CARGO", "color": "amber", "indent": True})
            _grp("door", door_rows)
        cleared = getattr(self, "_ewd_cleared", None)
        if not isinstance(cleared, set):
            cleared = set()
            self._ewd_cleared = cleared
        active = {gid for gid, _rows in groups}
        cleared.intersection_update(active)
        # CLR presses from before this process are already on the Fenix counter.
        if not getattr(self, "_ewd_clr_seeded", False):
            _btn_cache = getattr(self, "_lv_cache", {}) or {}
            # Wait until the park-brake key is in, so CONFIG PARK BRK is part of the cleared set.
            if (
                ("L:S_ECAM_CLR_RIGHT" in _btn_cache or "L:S_ECAM_CLR_LEFT" in _btn_cache)
                and "L:S_MIP_PARKING_BRAKE" in _btn_cache
            ):
                self._ewd_clr_seeded = True
                if (
                    float(_btn_cache.get("L:S_ECAM_CLR_RIGHT") or 0) > 0.5
                    or float(_btn_cache.get("L:S_ECAM_CLR_LEFT") or 0) > 0.5
                ):
                    for gid, _rows in groups:
                        if gid in ("to-speeds", "athr", "baro-ref", "athr-lim"):
                            continue
                        cleared.add(gid)
        if clr_edge:
            for gid, _rows in groups:
                if gid not in cleared:
                    cleared.add(gid)
                    break
        for gid, rows in groups:
            if gid not in cleared:
                left.extend(rows)
        # RIGHT — green memos / cyan T.O-LDG blocks
        def _pws_off() -> bool:
            raw = (getattr(self, "_lv_cache", {}) or {}).get("L:S_WR_PRED_WS")
            return raw is not None and float(raw) <= 0.5
        to_memo = bool(data.get("toMemo"))
        ldg_memo = bool(data.get("ldgMemo"))
        if to_memo:
            abrk_ok = str(data.get("autoBrk") or "").upper() == "MAX"
            right.append({"text": "T.O MEMO", "color": "cyan"})
            right.append({"text": "AUTO BRK......MAX", "color": "green" if abrk_ok else "cyan"})
            right.append({"text": "SIGNS.........ON", "color": "green" if data.get("seatBelts") else "cyan"})
            right.append({"text": "CABIN.........READY", "color": "green" if data.get("cabinReady") else "cyan"})
            right.append({"text": "SPLRS.........ARM", "color": "green" if data.get("splrsArm") else "cyan"})
            flaps = float(data.get("flaps") or 0)
            right.append({"text": "FLAPS.........T.O", "color": "green" if 0 < flaps <= 3 else "cyan"})
            right.append({"text": "T.O CONFIG...." + ("NORMAL" if data.get("toConfig") else "TEST"),
                          "color": "green" if data.get("toConfig") else "cyan"})
        elif ldg_memo:
            right.append({"text": "LDG MEMO", "color": "cyan"})
            right.append({"text": "LDG GEAR......DN", "color": "green" if data.get("gearDown") else "cyan"})
            right.append({"text": "SIGNS.........ON", "color": "green" if data.get("seatBelts") else "cyan"})
            right.append({"text": "CABIN.........READY", "color": "green" if data.get("cabinReady") else "cyan"})
            right.append({"text": "SPLRS.........ARM", "color": "green" if data.get("splrsArm") else "cyan"})
            flaps = float(data.get("flaps") or 0)
            right.append({"text": "FLAPS.........FULL", "color": "green" if flaps >= 3 else "cyan"})
        elif to_thrust:
            right.append({"text": "T.O INHIBIT", "color": "magenta"})
            right.append({"text": "IGNITION", "color": "green"})
            if _pws_off():
                right.append({"text": "PRED W/S OFF", "color": "green"})
        else:
            # Fenix keeps the green PARK BRK memo beside the red CONFIG PARK BRK ON warning.
            if data.get("parkBrk"):
                right.append({"text": "PARK BRK", "color": "green"})
            _memo_cache = getattr(self, "_lv_cache", {}) or {}
            def _memo_lv(*names: str) -> float:
                for _n in names:
                    if _memo_cache.get(_n) is None:
                        continue
                    try:
                        return float(_memo_cache.get(_n) or 0)
                    except (TypeError, ValueError):
                        continue
                return 0.0
            # Spoilers armed: the arm detent is 1, a missing key stays off.
            if _memo_lv("L:A_FC_SPEEDBRAKE", "L:S_PED_SPLR_ARM", "L:S_SPOILER_ARM") >= 0.5:
                right.append({"text": "GND SPLRS ARMED", "color": "green"})
            if _memo_lv("L:S_OH_SIGNS") >= 0.5:
                right.append({"text": "SEAT BELTS", "color": "green"})
            # 0=OFF, 1=AUTO, 2=ON. The memo is the ON position, or the Fenix memo bit.
            if _memo_lv("L:S_OH_SIGNS_SMOKING") >= 1.5 or _memo_lv("L:A32NX_NO_SMOKING_MEMO") > 0.5:
                right.append({"text": "NO SMOKING", "color": "green"})
            if _memo_lv(
                "L:A32NX_HYD_NW_STRG_DISC_ECAM_MEMO",
                "L:S_HYD_NW_STRG_DISC",
                "L:I_HYD_NW_STRG_DISC",
                "L:B_NW_STRG_DISC",
            ) > 0.5:
                right.append({"text": "NW STRG DISC", "color": "green"})
            if _pws_off():
                right.append({"text": "PRED W/S OFF", "color": "green"})
            abrk = str(data.get("autoBrk") or "").strip()
            if abrk:
                right.append({"text": f"AUTO BRK {abrk}", "color": "green"})
            # TCAS STBY only when the XPDR mode LVar is really standby (0). A missing read is not standby.
            _xpdr_raw = (getattr(self, "_lv_cache", {}) or {}).get("L:S_XPDR_MODE")
            if _xpdr_raw is not None and int(round(float(_xpdr_raw))) == 0:
                right.append({"text": "TCAS STBY", "color": "green"})
            if data.get("toConfig"):
                right.append({"text": "T.O CONFIG NORMAL", "color": "green"})
            _msg_cache = getattr(self, "_lv_cache", {}) or {}
            _msg_lit = any(
                float(_msg_cache.get(name) or 0) > 0.5
                for name in (
                    "L:I_MIP_ATC_MSG_CAPT_U", "L:I_MIP_ATC_MSG_CAPT_L",
                    "L:I_MIP_ATC_MSG_FO_U", "L:I_MIP_ATC_MSG_FO_L",
                )
            )
            # Count is the Fenix memo. Lamps stay at 0 while the line is on the glass.
            _comp_n = _memo_lv("L:A32NX_COMPANY_MSG_COUNT", "L:N_COMPANY_MSG_COUNT")
            if _msg_lit or _comp_n > 0.5:
                right.append({"text": "COMPANY MSG", "color": "green"})
        if data.get("toInhibit"):
            right.append({"text": "T.O INHIBIT", "color": "magenta"})
        if data.get("ldgInhibit"):
            right.append({"text": "LDG INHIBIT", "color": "magenta"})
        # Bleed open replaces AVAIL. Fenix never shows both at once.
        _apu_bleed = bool(data.get("apuBleedOn") or data.get("apuBleed"))
        if data.get("apuAvail") and not _apu_bleed:
            right.append({"text": "APU AVAIL", "color": "green"})
        if _apu_bleed:
            right.append({"text": "APU BLEED", "color": "green"})
        if data.get("antiIceWing"):
            right.append({"text": "WING A.ICE", "color": "green"})
        if data.get("antiIceEng1") or data.get("antiIceEng2"):
            right.append({"text": "ENG A.ICE", "color": "green"})
        # Green EXT PWR only when the overhead switch is a real ON (0/1), not a garbage S_ reading.
        _ext_s = float(data.get("extS") or 0)
        if data.get("extPwrSw") and 0.5 < _ext_s < 1.5 and not (
            data.get("gen1") or data.get("gen2") or data.get("apuGen")
        ):
            right.append({"text": "EXT PWR", "color": "green"})
        if data.get("ignition"):
            right.append({"text": "IGNITION", "color": "green"})

        # Deduplicate preserving order
        def _dedupe(rows):
            seen = set()
            out = []
            for r in rows:
                t = r.get("text") or ""
                # CONFIG is a repeated FWC group title (slats, then flaps).
                if not t or (t in seen and t != "CONFIG"):
                    continue
                seen.add(t)
                out.append(r)
            return out[:10]

        left = _dedupe(left)
        right = _dedupe(right)
        # The lines Fenix is drawing on the Upper ECAM replace the built memos.
        live_ewd = getattr(self, "_fenix_ewd", None) or {}
        # Keep the last real Fenix page across packet gaps. A 2.5 s hole was
        # swapping in the built memo and the glass flickered.
        if (live_ewd.get("sawLeft") or live_ewd.get("sawRight")) and (
            time.time() - float(live_ewd.get("ts") or 0)
        ) < 30.0:
            left = list(live_ewd.get("left") or [])
            right = list(live_ewd.get("right") or [])
        data["ecamWarnings"] = [r["text"] for r in left]
        data["ewdLeft"] = left
        data["ewdRight"] = right

    def _apply_ir_glass(self, data: dict) -> None:
        """Follow the Fenix upper ECAM, not the align lamps.

        The lamps stay on after the glass already says IR ALIGNED, and the
        remaining-time LVar runs about a minute ahead of the green memo.
        Attitude comes up one minute after align starts. Heading, the ND and
        GPS PRIMARY wait until that memo is gone. The ISIS waits 90 seconds.
        """
        live = getattr(self, "_fenix_ewd", None) or {}
        fresh = (time.time() - float(live.get("ts") or 0)) < 30.0
        texts = [
            str(r.get("text") or "").upper()
            for r in list(live.get("left") or []) + list(live.get("right") or [])
        ]
        powered = bool(
            data.get("acLive") or data.get("duPowered")
            or data.get("extOnLamp") or data.get("extPwr")
        )
        any_on = (
            float(data.get("adirs1") or 0) >= 0.5
            or float(data.get("adirs2") or 0) >= 0.5
            or float(data.get("adirs3") or 0) >= 0.5
        )
        lamps = bool(
            data.get("ir1Aligning") or data.get("ir2Aligning") or data.get("ir3Aligning")
        )
        if lamps and not getattr(self, "_ir_lamp_was", False):
            # A new flight lights the ALIGN lamps. The old heading must go at that moment.
            self._ir_att_t0 = time.time()
            self._ir_seen_in = False
            self._ir_nav_done = False
            self._ir_minutes = 0
            self._ir_over7 = False
            self._fenix_align_hold = False
        self._ir_lamp_was = lamps
        if not powered or (not any_on and not lamps):
            self._ir_att_t0 = None
            self._ir_seen_in = False
            self._ir_nav_done = False
            self._ir_minutes = 0
            self._ir_over7 = False
            data["isisAtt"] = False
            data["attValid"] = False
            data["hdgValid"] = False
            data["adirsAligned"] = False
            return
        in_line = ""
        done_line = False
        not_line = False
        for text in texts:
            if "IR NOT ALIGNED" in text:
                not_line = True
            elif "IR IN ALIGN" in text:
                in_line = text
            elif "IR ALIGNED" in text:
                done_line = True
        if fresh and in_line:
            if getattr(self, "_ir_nav_done", False) or not getattr(self, "_ir_seen_in", False):
                self._ir_att_t0 = time.time()
            self._ir_seen_in = True
            self._ir_nav_done = False
            self._fenix_align_hold = False
            over7 = "IR IN ALIGN >" in in_line or "IR IN ALIGN>" in in_line
            found = re.search(r"IR IN ALIGN\s+(\d+)", in_line)
            self._ir_over7 = bool(over7)
            self._ir_minutes = 8 if over7 else (int(found.group(1)) if found else 0)
        elif fresh and (done_line or getattr(self, "_ir_seen_in", False)) and not not_line:
            self._ir_nav_done = True
            self._ir_over7 = False
            self._ir_minutes = 0
        if (
            data.get("adirsAligned") and data.get("hdgValid")
            and not lamps and not in_line and not not_line
            and fresh
            and texts
            and not getattr(self, "_ir_seen_in", False)
        ):
            # Joined a flight that is already aligned. Do not run the 90 s ISIS wait.
            data["isisAtt"] = True
            self._ir_nav_done = True
            return
        if not getattr(self, "_ir_att_t0", None):
            self._ir_att_t0 = time.time()
        elapsed = time.time() - float(self._ir_att_t0)
        data["isisAtt"] = bool(getattr(self, "_ir_nav_done", False) or elapsed >= 90.0)

        def _aligned_out() -> None:
            data["ir1Aligning"] = False
            data["ir2Aligning"] = False
            data["ir3Aligning"] = False
            data["ir1Aligned"] = float(data.get("adirs1") or 0) >= 0.5
            data["ir2Aligned"] = float(data.get("adirs2") or 0) >= 0.5
            data["ir3Aligned"] = float(data.get("adirs3") or 0) >= 0.5
            data["adirsAligned"] = True
            data["attValid"] = True
            data["hdgValid"] = True
            data["gpsPrimary"] = True
            data["alignMinutes"] = 0
            data["alignLeftMs"] = 0.0
            data["isisAtt"] = True

        def _aligning_out() -> None:
            data["ir1Aligning"] = True
            data["ir2Aligning"] = True
            data["ir3Aligning"] = True
            data["ir1Aligned"] = False
            data["ir2Aligned"] = False
            data["ir3Aligned"] = False
            data["adirsAligned"] = False
            data["attValid"] = elapsed >= 60.0
            data["hdgValid"] = False
            data["gpsPrimary"] = False
            minutes = int(getattr(self, "_ir_minutes", 0) or 0)
            if minutes > 0:
                data["alignMinutes"] = minutes
                data["alignLeftMs"] = float(minutes) * 60000.0

        if not_line:
            data["attValid"] = False
            data["hdgValid"] = False
            data["adirsAligned"] = False
            data["gpsPrimary"] = False
            data["isisAtt"] = False
            return
        if getattr(self, "_ir_nav_done", False):
            _aligned_out()
            return
        if getattr(self, "_ir_seen_in", False) or in_line:
            _aligning_out()
            return
        # No Fenix memo yet. Lamps may still be the only sign. Attitude still
        # comes up at one minute, heading stays down while a lamp is lit.
        if data.get("ir1Aligning") or data.get("ir2Aligning") or data.get("ir3Aligning"):
            data["attValid"] = elapsed >= 60.0
            data["hdgValid"] = False
            data["adirsAligned"] = False
            data["gpsPrimary"] = False

    def _patch_fast_lvars_inplace(self, data: dict, lvars) -> None:
        """In-place FCU / brightness patch from LVar cache (no SimConnect .value)."""
        fcu_spd = self._lv(lvars, "L:N_FCU_SPEED")
        fcu_hdg = self._lv(lvars, "L:N_FCU_HEADING")
        fcu_alt_raw = self._lv(lvars, "L:N_FCU_ALTITUDE")
        fcu_vs = self._pick_fcu_vs(
            self._lv(lvars, "L:N_FCU_VERTICAL_SPEED"),
            self._lv(lvars, "L:N_FCU_VS"),
            self._lv(lvars, "L:S_FCU_VERTICAL_SPEED"),
        )
        fcu_alt = fcu_alt_raw * 100.0 if 0 < fcu_alt_raw <= 450 else fcu_alt_raw
        # Sticky last-good EFIS (None ticks must not reset mode to ROSE ILS=0)
        if not hasattr(self, "_last_nd_mode"):
            self._last_nd_mode = 3
            self._last_nd_zoom = 2
        cache = getattr(self, "_lv_cache", {})
        if "L:S_FCU_EFIS1_ND_MODE" in cache and cache["L:S_FCU_EFIS1_ND_MODE"] is not None:
            self._last_nd_mode = int(round(cache["L:S_FCU_EFIS1_ND_MODE"]))
        elif "L:A_FCU_EFIS1_ND_MODE" in cache and cache["L:A_FCU_EFIS1_ND_MODE"] is not None:
            # A_ anim is often 0..1 mapped across modes — only trust if looks like enum 0..4
            am = float(cache["L:A_FCU_EFIS1_ND_MODE"])
            if 0 <= am <= 4.5:
                self._last_nd_mode = int(round(am))
        if "L:S_FCU_EFIS1_ND_ZOOM" in cache and cache["L:S_FCU_EFIS1_ND_ZOOM"] is not None:
            self._last_nd_zoom = int(round(cache["L:S_FCU_EFIS1_ND_ZOOM"]))
        elif "L:N_FCU_EFIS1_ND_ZOOM" in cache and cache["L:N_FCU_EFIS1_ND_ZOOM"] is not None:
            self._last_nd_zoom = int(round(cache["L:N_FCU_EFIS1_ND_ZOOM"]))
        nd_mode = self._last_nd_mode
        nd_zoom = self._last_nd_zoom
        nd_ranges = (10, 20, 40, 80, 160, 320)
        nd_range = nd_ranges[nd_zoom] if 0 <= nd_zoom < len(nd_ranges) else 40
        pfd_bright = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_CO")
        ecam_u = self._lv(lvars, "L:N_DISPLAY_BRIGHTNESS_ECAM_U")
        annun = self._lv(lvars, "L:N_BRIGHTNESS_ANNUNCIATORS")
        fd = self._lv(lvars, "L:I_FCU_EFIS1_FD") > 0.5
        nd_wxr = (
            self._lv(lvars, "L:I_FCU_EFIS1_WXR") > 0.5
            or self._lv(lvars, "L:A_FCU_EFIS1_WXR") > 0.5
            or self._lv(lvars, "L:I_ND_WXR") > 0.5
            or 0.5 < self._lv(lvars, "L:S_FCU_EFIS1_WXR") <= 1.5
        )
        fenix_du_on = bool(annun > 0.1 and (pfd_bright > 0.05 or ecam_u > 0.05))
        if not hasattr(self, "_sticky_ext_on"):
            self._sticky_ext_on = False
            self._sticky_ac_live = False
        # Keep BAT/EXT fresh even on partial path (same rules as full read)
        bat1 = self._lv(lvars, "L:S_OH_ELEC_BAT1") > 0.5
        bat2 = self._lv(lvars, "L:S_OH_ELEC_BAT2") > 0.5
        _ext_s = self._lv(lvars, "L:S_OH_ELEC_EXT_PWR")
        ext_sw = (0.5 < _ext_s < 1.5)
        # The slow LVar request often returns None and must not look like "lamp off".
        # The sim-frame stream is the reading that actually arrives.
        _aqp = getattr(self, "_aq_cache", {}) or {}

        def _bit(name: str):
            if name in _aqp and _aqp.get(name) is not None:
                return True, float(_aqp.get(name) or 0) > 0.5
            if name in cache and cache.get(name) is not None:
                return True, float(cache.get(name) or 0) > 0.5
            return False, False

        l_known, ext_l = _bit("L:I_OH_ELEC_EXT_PWR_L")
        _power_known = bool(
            l_known
            or "L:I_DU_PFD_CPT" in cache
            or "L:B_EWD_ON" in cache
        )
        u_known, ext_u = _bit("L:I_OH_ELEC_EXT_PWR_U")
        _on_known, ext_on_alt = _bit("L:I_OH_ELEC_EXT_PWR_ON")
        if not _on_known:
            ext_on_alt = self._lv(lvars, "L:I_OH_ELEC_EXT_PWR_ON") > 0.5
        _ms_known, msfs_ext_on = _bit("EXTERNAL POWER ON")
        if not _ms_known:
            _ms_known, msfs_ext_on = _bit("EXTERNAL_POWER_ON")
        if not _ms_known:
            msfs_ext_on = self._lv(lvars, "EXTERNAL POWER ON") > 0.5
        if not msfs_ext_on:
            msfs_ext_on = self._msfs_flag("EXTERNAL_POWER_ON", "EXTERNAL POWER ON")
        _av_known, msfs_ext_avail = _bit("EXTERNAL POWER AVAILABLE")
        if not _av_known:
            _av_known, msfs_ext_avail = _bit("EXTERNAL_POWER_AVAILABLE")
        if not _av_known:
            msfs_ext_avail = self._lv(lvars, "EXTERNAL POWER AVAILABLE") > 0.5
        if not msfs_ext_avail:
            msfs_ext_avail = self._msfs_flag("EXTERNAL_POWER_AVAILABLE", "EXTERNAL POWER AVAILABLE")
        fenix_on = bool(ext_sw or ext_l or ext_on_alt)
        ac1_v_p = float(data.get("ac1V") or 0)
        ac_ess_v_p = float(data.get("acEssV") or 0)
        fenix_du_lit = bool(
            self._lv(lvars, "L:I_DU_PFD_CPT") > 0.5
            or self._lv(lvars, "L:B_EWD_ON") > 0.5
        )
        # Blue ON lamp when SimConnect returns it. If that LVar is missing, the
        # AVAIL lamp being out while the GPU is still there is the ON state.
        # AVAIL lit, or no GPU, stays dark. Batteries do not power the displays.
        fenix_on_evidenced = bool(
            ext_l or ext_on_alt or ext_sw or self._ext_button_on()
            or (u_known and not ext_u and msfs_ext_on and msfs_ext_avail)
        )
        avail_only_p = bool(ext_u and not fenix_on_evidenced)
        ext_on_pb = bool(fenix_on_evidenced) and not avail_only_p
        if ext_on_pb:
            self._ext_on_hold = True
        elif (l_known and not ext_l) or ext_u or not msfs_ext_avail:
            self._ext_on_hold = False
        ext_on_pb = bool(ext_on_pb or getattr(self, "_ext_on_hold", False))
        ext_avail = bool((ext_u or msfs_ext_avail) and not ext_on_pb)
        data["bat1"] = bat1
        data["bat2"] = bat2
        data["extAvail"] = ext_avail
        data["extPwrSw"] = bool(ext_sw)
        data["extU"] = bool(ext_u)
        data["extL"] = bool(ext_l)
        data["extAvailLamp"] = bool(ext_u)
        if _power_known:
            data["extPwrPb"] = bool(ext_on_pb)
            data["extOnLamp"] = bool(ext_on_pb)
        else:
            data["extPwrPb"] = None
            data["extOnLamp"] = None
        data["extS"] = round(float(_ext_s), 2)
        data["msfsExtOn"] = bool(msfs_ext_on)
        pot_up_p = (pfd_bright > 0.05 or ecam_u > 0.05 or annun > 0.05)
        if pfd_bright == 0 and ecam_u == 0 and annun == 0:
            pot_up_p = True
        # EXT ON lamp + MSFS GPU = bus live (BAT LVars often stay 0)
        # Batteries and the DU-lit flag do not power the screens. The blue ON lamp does.
        bus_live_p = bool(ac1_v_p > 90 or ac_ess_v_p > 90 or ext_on_pb)
        fenix_du_on = bool(ext_on_pb)
        if not hasattr(self, "_ext_feed_hi"):
            self._ext_feed_hi = 0
        if ext_on_pb and bus_live_p:
            self._ext_feed_hi = 2
            self._sticky_ext_on = True
        else:
            self._ext_feed_hi = 0
            self._sticky_ext_on = False
        ext_feeding_p = bool(ext_on_pb and bus_live_p)
        fenix_ac_live_p = bool(fenix_du_lit)
        # APU online is an AC source. GPU disconnect on pushback must not look like cold & dark.
        def _apu_lv(name: str) -> float:
            if name in cache and cache.get(name) is not None:
                return float(cache.get(name) or 0)
            req = lvars.get(name) if lvars else None
            if req is None:
                return 0.0
            try:
                val = req.value
            except Exception:
                return 0.0
            if val is None:
                return 0.0
            cache[name] = float(val)
            return float(val)
        _apu_sw = _apu_lv("L:S_OH_ELEC_APU_GENERATOR") > 0.5
        _apu_master = _apu_lv("L:S_OH_ELEC_APU_MASTER") > 0.5
        _apu_avail_lt = _apu_lv("L:I_OH_ELEC_APU_START_U") > 0.5
        _apu_n = _apu_lv("L:A320_Sound:APU_N1") or _apu_lv("L:N_APU_N") or float(data.get("apuN") or 0)
        if 0 < _apu_n <= 1.5:
            _apu_n *= 100.0
        # Green AVAIL light means the APU is up. GPU off during pushback stays powered.
        if _apu_avail_lt or _apu_n >= 95.0 or (_apu_sw and _apu_master):
            data["apuGen"] = True
            data["apuAvail"] = bool(_apu_avail_lt or _apu_n >= 95.0)
            if _apu_n > 0:
                data["apuN"] = _apu_n
        # Running engines power the buses. EXT off must not blank the glass.
        _n2a = float(data.get("n2_1") or 0)
        _n2b = float(data.get("n2_2") or 0)
        _n1a = float(data.get("n1_1") or 0)
        _n1b = float(data.get("n1_2") or 0)
        eng_run = _n2a >= 50.0 or _n2b >= 50.0 or _n1a >= 24.0 or _n1b >= 24.0
        if eng_run and (_n2a >= 50.0 or _n1a >= 24.0):
            data["gen1"] = True
        if eng_run and (_n2b >= 50.0 or _n1b >= 24.0):
            data["gen2"] = True
        # Cockpit truth is the blue ON lamp, a running APU, the engines, or a lit DU.
        # MSFS EXTERNAL POWER ON stays 1 while only the AVAIL lamp is lit.
        # Annunciator brightness stays 1 on a cold aircraft and must not light the DUs.
        has_ac = bool(
            ext_on_pb or eng_run or fenix_du_lit or data.get("apuGen")
        )
        if not has_ac:
            self._sticky_ac_live = False
            self._sticky_ext_on = False
            self._ext_feed_hi = 0
        if has_ac and bus_live_p:
            self._sticky_ac_live = True
        data["extPwr"] = bool(ext_feeding_p or (ext_on_pb and msfs_ext_on)) if has_ac else False
        if has_ac and (
            bus_live_p or self._sticky_ac_live or ext_on_pb
            or data.get("apuGen") or data.get("gen1") or data.get("gen2") or fenix_ac_live_p
        ):
            data["acLive"] = True
            data["fenixDuOn"] = True
            data["coldDark"] = False
            data["batOnly"] = False
            data["panelOn"] = True
            data["duPowered"] = True
            if not data.get("extPwr") and ext_on_pb:
                data["extPwr"] = True
        elif not _power_known:
            data["acLive"] = None
            data["coldDark"] = None
            data["fenixDuOn"] = None
            data["duPowered"] = None
            data["extPwr"] = None
        else:
            data["acLive"] = False
            data["coldDark"] = True
            data["fenixDuOn"] = False
            data["panelOn"] = False
            data["duPowered"] = False
            data["extPwr"] = False
            self._sticky_ac_live = False
            self._sticky_ext_on = False
            self._ext_feed_hi = 0
        # Dark-to-lit self-test is decided in the running loop. Do not start one from this first read.
        data["selfTestToken"] = int(getattr(self, "_self_test_token", 0))
        def _air_c(raw):
            if raw is None:
                return None
            try:
                v = float(raw)
            except (TypeError, ValueError):
                return None
            if v > 200.0:
                v = (v - 491.67) * 5.0 / 9.0
            if -80.0 <= v <= 70.0:
                return round(v, 1)
            return None
        _aq_air = getattr(self, "_aq_cache", {}) or {}
        _sat_live = _air_c(_aq_air.get("AMBIENT_TEMPERATURE"))
        _tat_live = _air_c(_aq_air.get("TOTAL_AIR_TEMPERATURE"))
        # NAV selected is not enough. Fenix prints TAT/SAT only after the ADIRS are aligned.
        _irs_on = bool(data.get("adirsAligned") or data.get("attValid"))
        if not _irs_on:
            data["satC"] = None
            data["tatC"] = None
            data["tatValid"] = False
        else:
            if _sat_live is not None:
                data["satC"] = _sat_live
            if _tat_live is not None:
                data["tatC"] = _tat_live
            elif _sat_live is not None:
                data["tatC"] = _sat_live
            data["tatValid"] = data.get("satC") is not None
        live_ewd = getattr(self, "_fenix_ewd", None) or {}
        if live_ewd.get("temps") and (time.time() - float(live_ewd.get("ts") or 0)) < 2.5:
            data["tatC"] = live_ewd.get("tat")
            data["satC"] = live_ewd.get("sat")
            data["tatValid"] = data.get("tatC") is not None or data.get("satC") is not None
        if fcu_spd > 0:
            data["fcuSpd"] = fcu_spd
        # Always trust Fenix FCU HDG (0° = North is valid — never fall back to current hdg)
        if "L:N_FCU_HEADING" in cache and cache["L:N_FCU_HEADING"] is not None:
            data["fcuHdg"] = ((float(cache["L:N_FCU_HEADING"]) % 360.0) + 360.0) % 360.0
        elif fcu_hdg is not None and float(fcu_hdg) >= 0:
            data["fcuHdg"] = ((float(fcu_hdg) % 360.0) + 360.0) % 360.0
        if fcu_alt > 0:
            data["fcuAlt"] = fcu_alt
        data["fcuVs"] = fcu_vs
        if "L:S_FCU_VERTICAL_SPEED" in cache and cache["L:S_FCU_VERTICAL_SPEED"] is not None:
            data["vsMode"] = float(cache["L:S_FCU_VERTICAL_SPEED"])
        data["spdManaged"] = self._lv(lvars, "L:I_FCU_SPEED_MANAGED") > 0.5
        data["hdgManaged"] = self._lv(lvars, "L:I_FCU_HEADING_MANAGED") > 0.5
        if "L:B_FCU_HEADING_DASHED" in cache:
            data["hdgDashed"] = float(cache["L:B_FCU_HEADING_DASHED"] or 0) > 0.5
        else:
            data["hdgDashed"] = bool(data.get("hdgManaged"))
        data["altManaged"] = self._lv(lvars, "L:I_FCU_ALT_MANAGED") > 0.5
        data["ndMode"] = nd_mode
        data["ndRange"] = nd_range
        data["ndZoom"] = nd_zoom
        data["ndWxr"] = nd_wxr
        data["fd"] = fd
        # additive: keep WXR pedestal + TCAS fresh on every fast LVar patch
        if "L:S_WR_SYS" in cache and cache["L:S_WR_SYS"] is not None:
            data["wxrSys"] = int(round(float(cache["L:S_WR_SYS"])))
        elif self._lv(lvars, "L:S_WR_SYS") is not None:
            data["wxrSys"] = int(round(self._lv(lvars, "L:S_WR_SYS")))
        if "L:S_WR_MODE" in cache and cache["L:S_WR_MODE"] is not None:
            _mi = int(round(float(cache["L:S_WR_MODE"])))
            data["wxrMode"] = _mi
            data["wxrModeName"] = ("WX", "WX+T", "MAP")[_mi] if 0 <= _mi < 3 else "WX"
        if "L:N_WR_TILT" in cache and cache["L:N_WR_TILT"] is not None and abs(float(cache["L:N_WR_TILT"])) > 0.01:
            data["wxrTilt"] = max(-15.0, min(15.0, float(cache["L:N_WR_TILT"])))
        elif "L:A_WR_TILT" in cache and cache["L:A_WR_TILT"] is not None:
            _at = float(cache["L:A_WR_TILT"])
            data["wxrTilt"] = max(-15.0, min(15.0, _at if abs(_at) <= 15 else (_at - 50.0) * 0.3))
        if "L:S_WR_TEST" in cache:
            data["wxrTest"] = float(cache["L:S_WR_TEST"] or 0) > 0.5
        data["wxrAuto"] = (
            float(cache.get("L:S_WR_AUTO") or 0) > 0.5
            or float(cache.get("L:B_WR_AUTO") or 0) > 0.5
            or self._lv(lvars, "L:S_WR_AUTO") > 0.5
            or self._lv(lvars, "L:B_WR_AUTO") > 0.5
        )
        data["wxrOn"] = bool(data.get("wxrSys", 0) >= 1) or float(cache.get("L:B_WR_ON") or 0) > 0.5
        data["terrOnNd"] = self._compute_terr_on_nd(lvars)
        if "L:S_XPDR_MODE" in cache and cache["L:S_XPDR_MODE"] is not None:
            data["xpdrMode"] = int(round(float(cache["L:S_XPDR_MODE"])))
        else:
            data["xpdrMode"] = int(round(self._lv(lvars, "L:S_XPDR_MODE")))
        data["taOnly"] = self._compute_ta_only(lvars, data)
        if "L:S_XPDR_OPERATION" in cache and cache["L:S_XPDR_OPERATION"] is not None:
            data["xpdrOp"] = int(round(float(cache["L:S_XPDR_OPERATION"])))
        if "L:S_XPDR_ALTREPORTING" in cache:
            data["xpdrAltRptg"] = float(cache["L:S_XPDR_ALTREPORTING"] or 0) > 0.5
        if "L:S_TCAS_RANGE" in cache and cache["L:S_TCAS_RANGE"] is not None:
            data["tcasRange"] = int(round(float(cache["L:S_TCAS_RANGE"])))
        data["ls"] = self._captain_ls()
        data["ap1"] = self._lv(lvars, "L:I_FCU_AP1") > 0.5
        data["athr"] = self._lv(lvars, "L:I_FCU_ATHR") > 0.5
        # N_BARO_STD is the EFIS STD pull. S_BARO_STD stays 1 and must not force STD.
        std_n = cache.get("L:N_FCU_EFIS1_BARO_STD")
        if std_n is not None:
            data["std"] = float(std_n) > 0.5
        else:
            data["std"] = False
        # Live QNH from Fenix HPA LVar (KOHLSMAN alone lagged / stayed sticky)
        baro_hpa = cache.get("L:N_FCU_EFIS1_BARO_HPA")
        if baro_hpa is not None and 800.0 <= float(baro_hpa) <= 1100.0:
            data["qnh"] = float(baro_hpa)
        # Baro unit: MODE 0=inHg, 1=hPa
        baro_mode_raw = cache.get("L:S_FCU_EFIS1_BARO_MODE")
        if baro_mode_raw is not None:
            data["baroMode"] = 1 if float(baro_mode_raw) >= 0.5 else 0
            data["baroUnit"] = "hPa" if data["baroMode"] == 1 else "inHg"
        baro_inhg = cache.get("L:N_FCU_EFIS1_BARO_INHG")
        if baro_inhg is not None and 20.0 <= float(baro_inhg) <= 35.0:
            data["baroInHg"] = float(baro_inhg)
        elif data.get("qnh") is not None:
            data["baroInHg"] = float(data["qnh"]) * 0.0295299830714
        # EWD memos from OH / pedestal (fast)
        if "L:S_OH_SIGNS" in cache:
            data["seatBelts"] = cache["L:S_OH_SIGNS"] >= 0.5
        if "L:S_OH_SIGNS_SMOKING" in cache:
            # 0=off 1=auto 2=on — memo when auto/on
            data["noSmoke"] = cache["L:S_OH_SIGNS_SMOKING"] >= 0.5
        if "L:S_PED_SPLR_ARM" in cache or "L:S_SPOILER_ARM" in cache:
            data["splrsArm"] = (
                float(cache.get("L:S_PED_SPLR_ARM") or 0) > 0.5
                or float(cache.get("L:S_SPOILER_ARM") or 0) > 0.5
            )
        if any(k in cache for k in ("L:I_PED_AUTO_BRK_LO", "L:I_PED_AUTO_BRK_MED", "L:I_PED_AUTO_BRK_MAX")):
            if float(cache.get("L:I_PED_AUTO_BRK_MAX") or 0) > 0.5:
                data["autoBrk"] = "MAX"
            elif float(cache.get("L:I_PED_AUTO_BRK_MED") or 0) > 0.5:
                data["autoBrk"] = "MED"
            elif float(cache.get("L:I_PED_AUTO_BRK_LO") or 0) > 0.5:
                data["autoBrk"] = "LO"
            else:
                data["autoBrk"] = ""
        if "L:S_ECAM_TO" in cache:
            data["toConfig"] = cache["L:S_ECAM_TO"] > 0.5
        thr_t = cache.get("L:N_EWD_THRUST_LIMIT_TYPE")
        if thr_t is None:
            thr_t = cache.get("L:N_THR_LIMIT_MODE")
        thr_map = {0: "IDLE", 1: "CL", 2: "MCT", 3: "FLX", 4: "TOGA", 5: "MREV"}
        if thr_t is not None:
            data["thrLim"] = thr_map.get(int(round(float(thr_t))), "IDLE")
        # additive TLA → thrLim fallback when FADEC LVar stuck at IDLE/0
        tla1 = float(cache.get("GENERAL_ENG_THROTTLE_LEVER_POSITION:1") or data.get("tla1") or 0)
        tla2 = float(cache.get("GENERAL_ENG_THROTTLE_LEVER_POSITION:2") or data.get("tla2") or 0)
        # Fenix sometimes publishes 0..1
        if 0 < abs(tla1) <= 1.5:
            tla1 *= 100.0
        if 0 < abs(tla2) <= 1.5:
            tla2 *= 100.0
        data["tla1"] = tla1
        data["tla2"] = tla2

        def _rev_word(idx, tla):
            pct = None
            aq = getattr(self, "_aq_cache", {}) or {}
            raw = aq.get("TURB_ENG_REVERSE_NOZZLE_PERCENT:%d" % idx)
            if raw is not None:
                try:
                    pct = float(raw)
                except (TypeError, ValueError):
                    pct = None
            p = 0.0
            if pct is not None:
                p = pct * 100.0 if 0.0 < abs(pct) <= 1.5 else pct
            for name in (
                "L:A_ENG_REVERSER_%d" % idx,
                "L:N_ENG_REVERSER_%d" % idx,
                "L:S_ENG_REVERSER_%d" % idx,
                "L:A_REV_%d" % idx,
                "L:B_ENG_REV_%d" % idx,
            ):
                if cache.get(name) is None:
                    continue
                try:
                    lv = float(cache[name])
                except (TypeError, ValueError):
                    continue
                lv = lv * 100.0 if 0.0 < abs(lv) <= 1.5 else lv
                if lv > p:
                    p = lv
            # Amber while the reverser is moving, green when it is deployed.
            if p >= 90.0 or tla <= -15.0:
                return "green"
            if p > 1.0 or tla < -0.5:
                return "amber"
            return ""

        data["rev1"] = _rev_word(1, tla1)
        data["rev2"] = _rev_word(2, tla2)
        tla_m = max(tla1, tla2)
        n1m = max(float(data.get("n1_1") or 0), float(data.get("n1_2") or 0))
        # A descent with the limit LVar at IDLE is THR IDLE. Do not promote it to CL.
        _descending = float(data.get("vs") or 0) < -300.0 and not data.get("onGround")
        if (not _descending) and (data.get("thrLim") in (None, "", "IDLE") or (
            data.get("thrLim") == "IDLE" and (tla_m > 40 or n1m > 50)
        )):
            if tla_m < -2:
                data["thrLim"] = "MREV"
            elif tla_m > 90 or n1m > 95:
                data["thrLim"] = "TOGA"
            elif tla_m > 78 or n1m > 85:
                data["thrLim"] = "FLX"
            elif tla_m > 42 or n1m > 55:
                data["thrLim"] = "CL"
            else:
                data["thrLim"] = data.get("thrLim") or "IDLE"
        pfd_b = self._du_bright("L:A_DISPLAY_BRIGHTNESS_CO", "L:N_DISPLAY_BRIGHTNESS_CO")
        nd_b = self._du_bright("L:A_DISPLAY_BRIGHTNESS_CI_OUTER", "L:N_DISPLAY_BRIGHTNESS_CI")
        if nd_b is None:
            nd_b = self._du_bright("L:A_DISPLAY_BRIGHTNESS_CI", "L:N_DISPLAY_BRIGHTNESS_CI")
        ewd_b = self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_U", "L:N_DISPLAY_BRIGHTNESS_ECAM_U")
        sd_b = self._du_bright("L:A_DISPLAY_BRIGHTNESS_ECAM_L", "L:N_DISPLAY_BRIGHTNESS_ECAM_L")
        if pfd_b is not None:
            data["pfdBright"] = pfd_b
        if nd_b is not None:
            data["ndBright"] = nd_b
        if ewd_b is not None:
            data["ecamBrightU"] = ewd_b
        if sd_b is not None:
            data["ecamBrightL"] = sd_b
        pfd_fo = self._du_bright("L:A_DISPLAY_BRIGHTNESS_FO", "L:N_DISPLAY_BRIGHTNESS_FO")
        nd_fo = self._du_bright("L:A_DISPLAY_BRIGHTNESS_FI_OUTER", "L:N_DISPLAY_BRIGHTNESS_FI")
        if nd_fo is None:
            nd_fo = self._du_bright("L:A_DISPLAY_BRIGHTNESS_FI", "L:N_DISPLAY_BRIGHTNESS_FI")
        if pfd_fo is not None:
            data["pfdBrightFo"] = pfd_fo
        if nd_fo is not None:
            data["ndBrightFo"] = nd_fo
        # Sticky SD — ONLY S_* rising edge (I_* = Fenix auto lights → ignore)
        ecam_s_map = (
            ("L:S_ECAM_ENGINE", "ENG"), ("L:S_ECAM_BLEED", "BLEED"),
            ("L:S_ECAM_CAB_PRESS", "PRESS"), ("L:S_ECAM_ELEC", "ELEC"),
            ("L:S_ECAM_HYD", "HYD"), ("L:S_ECAM_FUEL", "FUEL"),
            ("L:S_ECAM_APU", "APU"), ("L:S_ECAM_COND", "COND"),
            ("L:S_ECAM_DOOR", "DOOR"), ("L:S_ECAM_WHEEL", "WHEEL"),
            ("L:S_ECAM_FCTL", "FCTL"), ("L:S_ECAM_STATUS", "STS"),
        )
        if not hasattr(self, "_ecam_s_prev"):
            self._ecam_s_prev = {}
        if not hasattr(self, "_ecam_s_seeded"):
            self._ecam_s_seeded = False
        # First ultra tick: seed only — avoid false rising edges / ALL latch at connect
        if not self._ecam_s_seeded:
            for lv_name, _page in ecam_s_map:
                self._ecam_s_prev[lv_name] = self._lv(lvars, lv_name)
            self._ecam_s_prev["L:S_ECAM_ALL"] = self._lv(lvars, "L:S_ECAM_ALL")
            self._ecam_s_seeded = True
            self._ecam_all_hi = 0
        page_hit = None
        for lv_name, page in ecam_s_map:
            cur = self._lv(lvars, lv_name)
            prev = float(self._ecam_s_prev.get(lv_name, 0))
            self._ecam_s_prev[lv_name] = cur
            # click-counter edge (Fenix S_ECAM_* stick at last count)
            if cur > prev + 0.25:
                page_hit = page
                self._ecam_all_latched = False
                break
        s_all = self._lv(lvars, "L:S_ECAM_ALL")
        prev_all = float(self._ecam_s_prev.get("L:S_ECAM_ALL", 0))
        self._ecam_s_prev["L:S_ECAM_ALL"] = s_all
        if s_all > prev_all + 0.25:
            self._ecam_all_latched = True
            self._ecam_all_until = time.time() + 24.0
        s_clr = self._lv(lvars, "L:S_ECAM_CLR")
        prev_clr = float(self._ecam_s_prev.get("L:S_ECAM_CLR", 0))
        self._ecam_s_prev["L:S_ECAM_CLR"] = s_clr
        if s_clr > prev_clr + 0.25:
            self._ecam_all_latched = False
        if getattr(self, "_ecam_all_latched", False) and time.time() > float(getattr(self, "_ecam_all_until", 0)):
            self._ecam_all_latched = False
        data["ecamAll"] = bool(getattr(self, "_ecam_all_latched", False))
        if page_hit:
            data["ecamPage"] = page_hit
            self._last_ecam_page = page_hit
            self._ecam_manual_until = time.time() + 1.5
            self._ecam_all_latched = False
            self._ecam_lamp = page_hit
            self._ecam_lamp_n = 99
        elif getattr(self, "_last_ecam_page", None):
            data["ecamPage"] = self._last_ecam_page
        # additive PLAN scroll via MCDU arrow click-counters
        self._update_plan_focus(data, lvars)
        # additive doors from ultra cache
        def _dopen(*names):
            for nm in names:
                if float(cache.get(nm) or 0) > 0.5 or self._lv(lvars, nm) > 0.5:
                    return True
            return False
        # Rewrite from the live point every tick so a closed door does not keep the ECAM line.
        _aq = getattr(self, "_aq_cache", {}) or {}

        def _point_open(*idxs: int) -> bool:
            for _i in idxs:
                if float(_aq.get(f"INTERACTIVE_POINT_OPEN:{_i}") or 0) > 20.0:
                    return True
                if float(_aq.get(f"EXIT_OPEN:{_i}") or 0) > 0.5:
                    return True
            return False

        # 1L=0, 2L=1 or 3, 1R=4, 2R=5 or 7, cargo 8/9/10. Both Fenix index sets.
        data["doorFwdL"] = _dopen("L:S_DOOR_1_L", "L:S_DOOR_FWD_LEFT", "L:A_DOOR_FWD_L", "L:A320_door_0") or _point_open(0)
        data["doorFwdR"] = _dopen("L:S_DOOR_1_R", "L:S_DOOR_FWD_RIGHT", "L:A_DOOR_FWD_R", "L:A320_door_1") or _point_open(4)
        data["doorAftL"] = _dopen("L:S_DOOR_2_L", "L:S_DOOR_AFT_LEFT", "L:S_DOOR_3_L", "L:A320_door_2") or _point_open(1, 3)
        data["doorAftR"] = _dopen("L:S_DOOR_2_R", "L:S_DOOR_AFT_RIGHT", "L:S_DOOR_3_R", "L:A320_door_3") or _point_open(5, 7)
        data["doorCargoFwd"] = _dopen("L:A320_door_4", "L:S_DOOR_CARGO_FWD", "L:S_DOOR_FWD_CARGO") or _point_open(8)
        data["doorCargoAft"] = _dopen("L:A320_door_5", "L:S_DOOR_CARGO_AFT", "L:S_DOOR_AFT_CARGO") or _point_open(9)
        data["doorBulk"] = _dopen("L:A320_bulk_door", "L:S_DOOR_BULK", "L:A320_door_bulk") or _point_open(10)
        data["doors"] = {
            "1L": {"open": data["doorFwdL"], "slide": _dopen("L:A320_slide_0"), "label": "CABIN"},
            "1R": {"open": data["doorFwdR"], "slide": _dopen("L:A320_slide_1"), "label": "CABIN"},
            "2L": {"open": data["doorAftL"], "slide": _dopen("L:A320_slide_2"), "label": "CABIN"},
            "2R": {"open": data["doorAftR"], "slide": _dopen("L:A320_slide_3"), "label": "CABIN"},
            "cargoFwd": {"open": data["doorCargoFwd"], "slide": False, "label": "FWD CARGO"},
            "cargoAft": {"open": data["doorCargoAft"], "slide": False, "label": "AFT CARGO"},
            "bulk": {"open": data["doorBulk"], "slide": False, "label": "BULK"},
        }
        self._paint_efb_doors(data["doors"])
        data["doorFwdL"] = bool(data["doors"]["1L"]["open"])
        data["doorFwdR"] = bool(data["doors"]["1R"]["open"])
        data["doorAftL"] = bool(data["doors"]["2L"]["open"])
        data["doorAftR"] = bool(data["doors"]["2R"]["open"])
        data["doorCargoFwd"] = bool(data["doors"]["cargoFwd"]["open"])
        data["doorCargoAft"] = bool(data["doors"]["cargoAft"]["open"])
        data["doorBulk"] = bool(data["doors"]["bulk"]["open"])
        if "L:S_WR_PRED_WS" in cache:
            data["wxrPws"] = float(cache["L:S_WR_PRED_WS"]) > 0.5
        if "L:N_THR_LIMIT_EPR" in cache:
            data["eprTarget"] = float(cache["L:N_THR_LIMIT_EPR"])
        # additive EFIS filters + EWD memo from ultra cache
        def _pb(*names):
            for nm in names:
                if nm in cache and float(cache.get(nm) or 0) > 0.5:
                    return True
            return False
        if any(k.startswith("L:S_FCU_EFIS1_") or k.startswith("L:I_FCU_EFIS1_") or k.startswith("L:A_FCU_EFIS1_") for k in cache):
            data["ndCstr"] = _pb("L:I_FCU_EFIS1_CSTR", "L:A_FCU_EFIS1_CSTR")
            data["ndWpt"] = _pb("L:I_FCU_EFIS1_WPT", "L:A_FCU_EFIS1_WPT")
            data["ndVord"] = _pb("L:I_FCU_EFIS1_VORD", "L:A_FCU_EFIS1_VORD")
            data["ndNdb"] = _pb("L:I_FCU_EFIS1_NDB", "L:A_FCU_EFIS1_NDB")
            data["ndArpt"] = _pb("L:I_FCU_EFIS1_ARPT", "L:A_FCU_EFIS1_ARPT")
            data["terrOnNd"] = self._compute_terr_on_nd(lvars)
        data["ndNav1"] = self._navaid_mode(1, lvars)
        data["ndNav2"] = self._navaid_mode(2, lvars)
        if "L:N_EWD_TO_MEMO" in cache or "L:B_EWD_TO_MEMO" in cache:
            data["toMemo"] = _pb("L:N_EWD_TO_MEMO", "L:B_EWD_TO_MEMO")
        if "L:N_EWD_LDG_MEMO" in cache or "L:B_EWD_LDG_MEMO" in cache:
            data["ldgMemo"] = _pb("L:N_EWD_LDG_MEMO", "L:B_EWD_LDG_MEMO")
        if "L:B_TO_INHIBIT" in cache:
            data["toInhibit"] = float(cache["L:B_TO_INHIBIT"]) > 0.5
        if "L:B_LDG_INHIBIT" in cache:
            data["ldgInhibit"] = float(cache["L:B_LDG_INHIBIT"]) > 0.5
        if "L:B_CABIN_READY" in cache or "L:I_OH_CABIN_READY" in cache:
            data["cabinReady"] = _pb("L:B_CABIN_READY", "L:I_OH_CABIN_READY")
        if "L:S_OH_ANTIICE_ENG1" in cache or "L:I_OH_ANTIICE_ENG1" in cache:
            data["antiIceEng1"] = _pb("L:S_OH_ANTIICE_ENG1", "L:I_OH_ANTIICE_ENG1")
        if "L:S_OH_ANTIICE_ENG2" in cache or "L:I_OH_ANTIICE_ENG2" in cache:
            data["antiIceEng2"] = _pb("L:S_OH_ANTIICE_ENG2", "L:I_OH_ANTIICE_ENG2")
        if "L:S_OH_ANTIICE_WING" in cache or "L:I_OH_ANTIICE_WING" in cache:
            data["antiIceWing"] = _pb("L:S_OH_ANTIICE_WING", "L:I_OH_ANTIICE_WING")
        if "L:I_OH_PNEUMATIC_PACK1_FAULT" in cache:
            data["pack1Off"] = float(cache["L:I_OH_PNEUMATIC_PACK1_FAULT"]) > 0.5 or (
                "L:S_OH_PNEUMATIC_PACK1" in cache and float(cache["L:S_OH_PNEUMATIC_PACK1"]) > 0.5
            )
        if "L:I_OH_PNEUMATIC_PACK2_FAULT" in cache or "L:S_OH_PNEUMATIC_PACK2" in cache:
            data["pack2Off"] = float(cache.get("L:I_OH_PNEUMATIC_PACK2_FAULT") or 0) > 0.5 or (
                "L:S_OH_PNEUMATIC_PACK2" in cache and float(cache["L:S_OH_PNEUMATIC_PACK2"]) > 0.5
            )
        if "L:I_MIP_MASTER_WARN_PB" in cache:
            data["masterWarn"] = float(cache["L:I_MIP_MASTER_WARN_PB"]) > 0.5
        if "L:I_MIP_MASTER_CAUT_PB" in cache:
            data["masterCaut"] = float(cache["L:I_MIP_MASTER_CAUT_PB"]) > 0.5
        if "L:S_OH_PNEUMATIC_APU_BLEED" in cache or "L:I_OH_PNEUMATIC_APU_BLEED" in cache:
            data["apuBleedOn"] = _pb("L:S_OH_PNEUMATIC_APU_BLEED", "L:I_OH_PNEUMATIC_APU_BLEED")
        # additive BLEED SD live (RAM AIR / X-BLEED) — optional Fenix LVars
        if "L:S_OH_PNEUMATIC_RAM_AIR" in cache or "L:I_OH_PNEUMATIC_RAM_AIR" in cache:
            data["ramAir"] = _pb("L:S_OH_PNEUMATIC_RAM_AIR", "L:I_OH_PNEUMATIC_RAM_AIR")
        if "L:S_OH_PNEUMATIC_X_BLEED" in cache:
            try:
                data["xBleed"] = float(cache.get("L:S_OH_PNEUMATIC_X_BLEED") or 0)
            except Exception:
                pass
        elif "L:S_OH_PNEUMATIC_CROSS_BLEED" in cache:
            try:
                data["xBleed"] = float(cache.get("L:S_OH_PNEUMATIC_CROSS_BLEED") or 0)
            except Exception:
                pass
        if "L:S_ENG_MASTER_1" in cache:
            data["eng1Master"] = cache["L:S_ENG_MASTER_1"] > 0.5
        elif float(data.get("n1_1") or 0) > 5:
            data["eng1Master"] = True
        if "L:S_ENG_MASTER_2" in cache:
            data["eng2Master"] = cache["L:S_ENG_MASTER_2"] > 0.5
        elif float(data.get("n1_2") or 0) > 5:
            data["eng2Master"] = True
        # GEN switches default ON in Fenix; missing LVar must not force GEN OFF
        n1a = float(data.get("n1_1") or 0)
        n1b = float(data.get("n1_2") or 0)
        n2a = float(data.get("n2_1") or 0)
        n2b = float(data.get("n2_2") or 0)
        eng1_up = n2a >= 50.0 or n1a >= 24.0
        eng2_up = n2b >= 50.0 or n1b >= 24.0
        if "L:S_OH_ELEC_GEN1" in cache:
            data["gen1"] = (cache["L:S_OH_ELEC_GEN1"] > 0.5 and n1a > 15) or eng1_up
        else:
            data["gen1"] = n1a > 15 or eng1_up
        if "L:S_OH_ELEC_GEN2" in cache:
            data["gen2"] = (cache["L:S_OH_ELEC_GEN2"] > 0.5 and n1b > 15) or eng2_up
        else:
            data["gen2"] = n1b > 15 or eng2_up
        # additive: EFB Ready/TurnAround → force AC live (Fenix volts/DU flags often 0 via SC)
        _apu_rpm = float(cache.get("L:A320_Sound:APU_N1") or data.get("apuN") or 0)
        if 0 < _apu_rpm <= 1.5:
            _apu_rpm *= 100.0
        _apu_up = (
            _apu_rpm >= 95.0
            or float(cache.get("L:I_OH_ELEC_APU_START_U") or 0) > 0.5
            or bool(data.get("apuGen"))
        )
        with _panel_lock:
            _ps_pwr = str(_panel_state.get("panelState") or "")
        _du_lit_u = (
            float(cache.get("L:I_DU_PFD_CPT") or 0) > 0.5
            or float(cache.get("L:B_EWD_ON") or 0) > 0.5
        )
        _src_u = bool(
            ext_on_pb or eng1_up or eng2_up or _apu_up or _du_lit_u or self._ext_button_on()
        )
        _grace_u = bool(
            getattr(self, "_ready_pwr_t", 0.0)
            and (time.time() - float(self._ready_pwr_t)) < 2.5
        )
        if _panel_state_is_irs_ready(_ps_pwr) and (_src_u or _grace_u):
            # Ready lights the glass only while a real source is there, or for a
            # moment after the click while the EXT lamp LVar is still catching up.
            data["panelState"] = _ps_pwr
            data["panelIrsReady"] = True
            data["acLive"] = True
            data["coldDark"] = False
            data["fenixDuOn"] = True
            data["duPowered"] = True
        elif _power_known and not _src_u and not _grace_u:
            data["panelState"] = _ps_pwr
            data["panelIrsReady"] = False
            data["gen1"] = False
            data["gen2"] = False
            data["apuGen"] = False
            data["extPwrPb"] = False
            data["extOnLamp"] = False
            data["extPwr"] = False
            data["acLive"] = False
            data["coldDark"] = True
            data["fenixDuOn"] = False
            data["duPowered"] = False
        # additive: keep Lower/Upper ECAM message lines in sync on ultra path
        # additive: IRS / ATT every fast frame (ultra cache) — fixes stuck No-IRS
        if any(k in cache for k in (
            "L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE",
            "L:I_OH_NAV_IR1_ALIGN", "L:B_ADIRS_IR1_ALIGNED", "L:B_EIS_ATT_VALID",
        )):
            a1 = _cache_num(cache, "L:S_OH_NAV_IR1_MODE", data.get("adirs1"))
            a2 = _cache_num(cache, "L:S_OH_NAV_IR2_MODE", data.get("adirs2"))
            a3 = _cache_num(cache, "L:S_OH_NAV_IR3_MODE", data.get("adirs3"))
            data["adirs1"] = a1
            data["adirs2"] = a2
            data["adirs3"] = a3
            aln1 = float(cache.get("L:I_OH_NAV_IR1_ALIGN") or 0) > 0.5
            aln2 = float(cache.get("L:I_OH_NAV_IR2_ALIGN") or 0) > 0.5
            aln3 = float(cache.get("L:I_OH_NAV_IR3_ALIGN") or 0) > 0.5
            data["ir1Aligning"] = aln1
            data["ir2Aligning"] = aln2
            data["ir3Aligning"] = aln3
            any_on = a1 >= 0.5 or a2 >= 0.5 or a3 >= 0.5
            any_aln = aln1 or aln2 or aln3
            b_ok = (
                float(cache.get("L:B_ADIRS_IR1_ALIGNED") or 0) > 0.5
                or float(cache.get("L:B_ADIRS_IR2_ALIGNED") or 0) > 0.5
                or float(cache.get("L:B_ADIRS_IR3_ALIGNED") or 0) > 0.5
                or float(cache.get("L:B_ADIRS_ALIGNED") or 0) > 0.5
            )
            with _panel_lock:
                ps = str(_panel_state.get("panelState") or "")
            data["panelState"] = ps
            data["panelIrsReady"] = _panel_state_is_irs_ready(ps)
            cold = _panel_state_is_cold(ps)
            ready = bool(data["panelIrsReady"])
            if ps != getattr(self, "_irs_panel", None):
                # EFB Ready / Cold and Dark, or a new flight, drops the old alignment.
                self._irs_panel = ps
                self._fenix_align_hold = False
                self._fenix_align_n = 0
                self._att_sticky = False
                self._hdg_sticky = False
                self._irs_cold_latch = bool(cold)
            if cold and a1 < 0.5 and a2 < 0.5 and a3 < 0.5:
                self._irs_cold_latch = False
            powered_irs = bool(
                data.get("acLive") or data.get("duPowered") or data.get("extPwr") or data.get("extOnLamp")
            )
            if (aln1 or aln2 or aln3) or (
                cold
                and getattr(self, "_irs_cold_latch", False)
                and powered_irs
                and (a1 >= 0.5 or a2 >= 0.5 or a3 >= 0.5)
                and not (aln1 or aln2 or aln3)
            ):
                # Align lamps are a new flight. Cold and Dark in the EFB name is not.
                self._irs_cold_latch = False
            if cold and getattr(self, "_irs_cold_latch", False):
                # Cold and Dark was just selected. Leftover NAV must not keep the horizon.
                any_on = False
                any_aln = False
                a1 = a2 = a3 = 0.0
                data["adirs1"] = 0.0
                data["adirs2"] = 0.0
                data["adirs3"] = 0.0
                self._fenix_align_hold = False
            # The selector can sit in NAV while the IRS are off. Attitude follows
            # Fenix's own bits. A live "IR IN ALIGN" line keeps the flags up.
            eis_att = float(cache.get("L:B_EIS_ATT_VALID") or 0) > 0.5
            eis_hdg = float(cache.get("L:B_EIS_HDG_VALID") or 0) > 0.5
            # EFB Ready is already aligned in Fenix. Cold and Dark never takes this path.
            soft = bool(ready and any_on and not any_aln and not cold)
            live_ewd = getattr(self, "_fenix_ewd", None) or {}
            ewd_fresh = (time.time() - float(live_ewd.get("ts") or 0)) < 30.0
            ewd_txt = " ".join(
                str(r.get("text") or "")
                for r in list(live_ewd.get("left") or []) + list(live_ewd.get("right") or [])
            ).upper()
            if ewd_fresh and ("IR IN ALIGN" in ewd_txt or "IR NOT ALIGNED" in ewd_txt):
                any_aln = True
            if ready and not cold:
                # EFB Ready is aligned at the click. A leftover align line must not hold it.
                any_aln = False
                any_on = True
                aln1 = aln2 = aln3 = False
                if a1 < 0.5:
                    a1 = 1.0
                if a2 < 0.5:
                    a2 = 1.0
                if a3 < 0.5:
                    a3 = 1.0
                data["adirs1"] = a1
                data["adirs2"] = a2
                data["adirs3"] = a3
                data["ir1Aligning"] = False
                data["ir2Aligning"] = False
                data["ir3Aligning"] = False
                soft = True
                self._fenix_align_hold = True
                self._fenix_align_n = 30
            # This Fenix build leaves B_EIS_ATT_VALID and B_ADIRS at 0 after alignment.
            # Aligned is: selectors on, ALIGN lamps out, and Fenix is not drawing the IR line.
            fenix_done = (
                any_on and not any_aln and ewd_fresh
                and bool(ewd_txt.strip())
                and "IR IN ALIGN" not in ewd_txt
                and "IR NOT ALIGNED" not in ewd_txt
                and not getattr(self, "_ir_seen_in", False)
            )
            if fenix_done:
                self._fenix_align_n = getattr(self, "_fenix_align_n", 0) + 1
            else:
                self._fenix_align_n = 0
            if self._fenix_align_n >= 30:
                self._fenix_align_hold = True
            if (
                any_aln or not any_on or not ewd_fresh
                or not ewd_txt.strip() or "IR IN ALIGN" in ewd_txt
            ):
                self._fenix_align_hold = False
            fenix_ok = bool(getattr(self, "_fenix_align_hold", False))
            any_ok = (b_ok or eis_att or fenix_ok) and not any_aln
            if any_aln:
                any_ok = False
                ir1_ok = ir2_ok = ir3_ok = False
            else:
                ir1_ok = (a1 >= 0.5) and (float(cache.get("L:B_ADIRS_IR1_ALIGNED") or 0) > 0.5 or soft or any_ok)
                ir2_ok = (a2 >= 0.5) and (float(cache.get("L:B_ADIRS_IR2_ALIGNED") or 0) > 0.5 or soft or any_ok)
                ir3_ok = (a3 >= 0.5) and (float(cache.get("L:B_ADIRS_IR3_ALIGNED") or 0) > 0.5 or soft or any_ok)
            data["ir1Aligned"] = bool(ir1_ok)
            data["ir2Aligned"] = bool(ir2_ok)
            data["ir3Aligned"] = bool(ir3_ok)
            data["adirsAligned"] = bool(any_ok and any_on and not any_aln)
            if not hasattr(self, "_att_sticky"):
                self._att_sticky = False
                self._hdg_sticky = False
                self._att_good_n = 0
                self._att_bad_n = 0
                self._ir_ok_n = 0
            if not any_on:
                self._ir_off_n = getattr(self, "_ir_off_n", 0) + 1
                self._ir_on_n = 0
            else:
                self._ir_on_n = getattr(self, "_ir_on_n", 0) + 1
                self._ir_off_n = 0
            irs_ready = bool(any_on and any_ok and not any_aln)
            if irs_ready:
                self._ir_ok_n = getattr(self, "_ir_ok_n", 0) + 1
            else:
                self._ir_ok_n = 0
            # EFB Ready soft path: snap ATT/HDG immediately (no 5-frame gate / B_EIS lag)
            if soft and any_on and not any_aln:
                self._ir_ok_n = max(getattr(self, "_ir_ok_n", 0), 5)
                self._att_sticky = True
                self._hdg_sticky = True
                data["attValid"] = True
                data["hdgValid"] = True
                data["gpsPrimary"] = True
            irs_ready_stable = irs_ready
            if soft and any_on and not any_aln:
                pass  # already snapped above
            elif (not any_on) or any_aln or (not any_ok) or (not irs_ready_stable):
                data["attValid"] = False
                data["hdgValid"] = False
                data["gpsPrimary"] = False
                self._att_sticky = False
                self._hdg_sticky = False
                self._att_good_n = 0
            else:
                self._att_good_n = getattr(self, "_att_good_n", 0) + 1
                self._att_bad_n = 0
                self._att_sticky = True
                data["attValid"] = True
                want_hdg = not (a1 >= 1.5 or a2 >= 1.5)
                data["hdgValid"] = bool(want_hdg and (eis_hdg or any_ok or self._hdg_sticky or data["attValid"]))
                self._hdg_sticky = bool(data["hdgValid"])
                data["gpsPrimary"] = bool(data["attValid"] and data["hdgValid"])
            # Keep align countdown live on ultra path (same armed-edge timer as full read)
            any_aln_now = bool(aln1 or aln2 or aln3)
            align_left_ms = 0.0
            for _aln in (
                "L:N_ADIRS_REMAINING_IR_ALIGNMENT_TIME", "L:N_ADIRS_ALIGN_TIME",
                "L:N_OH_NAV_IR_ALIGN_TIME", "L:N_OH_NAV_IR1_ALIGN_TIME",
            ):
                _av = float(cache.get(_aln) or 0)
                if _av > 0.05:
                    if _av <= 30:
                        align_left_ms = _av * 60.0 * 1000.0
                    elif _av <= 3600:
                        align_left_ms = _av * 1000.0
                    else:
                        align_left_ms = _av
                    break
            if not getattr(self, "_ir_align_seeded", False):
                self._ir_align_seeded = True
                self._align_t0 = None
                self._align_total_ms = 0.0
                self._align_all_off_n = 0
                self._align_armed = not any_aln_now
            if not any_aln_now:
                self._align_all_off_n = getattr(self, "_align_all_off_n", 0) + 1
                if self._align_all_off_n >= 8:
                    self._align_t0 = None
                    self._align_total_ms = 0.0
                    self._align_armed = True
            else:
                self._align_all_off_n = 0
                if getattr(self, "_align_armed", False) and not getattr(self, "_align_t0", None):
                    alat = abs(float(data.get("lat") or getattr(self, "_last_lat", 45.0) or 45.0))
                    if alat < 1.0:
                        alat = 45.0
                    if alat > 73.0:
                        total_min = 17.0
                    elif alat > 60.0:
                        total_min = 10.0
                    else:
                        total_min = 5.0 / max(0.2, math.cos(math.radians(alat)))
                    self._align_t0 = time.time()
                    self._align_total_ms = total_min * 60.0 * 1000.0
                    self._align_armed = False
            self._was_ir_aligning = any_aln_now
            if align_left_ms <= 0 and any_aln_now and getattr(self, "_align_t0", None):
                elapsed_ms = (time.time() - float(self._align_t0)) * 1000.0
                align_left_ms = max(0.0, float(getattr(self, "_align_total_ms", 0.0)) - elapsed_ms)
            data["alignLeftMs"] = float(align_left_ms)
            if any_aln_now and align_left_ms > 0:
                data["alignMinutes"] = int(max(1, math.ceil(align_left_ms / 60000.0)))
            else:
                data["alignMinutes"] = 0
        # Rebuild EWD left/right — throttle ~20 Hz (was every 100Hz frame → CPU spike)
        data["flaps"] = int(data.get("flapsHandle") or data.get("flaps") or 0)
        if data.get("gearDown") is None and data.get("gearHandle") is not None:
            data["gearDown"] = float(data.get("gearHandle") or 0) > 0.5
        title_u = str(data.get("title") or getattr(self, "_last_title", "") or "").upper()
        if "eprMode" not in data or data.get("eprMode") is None:
            data["eprMode"] = ("IAE" in title_u) or ("V2500" in title_u) or ("PW11" in title_u)
        # additive ISIS/ISFD every fast frame (ultra_hot owns E_/B_/S_ MIP_ISFD_*)
        self._fill_isis_block(data, lvars=lvars, aq=None)
        if "L:S_MIP_PARKING_BRAKE" in cache and float(cache.get("L:S_MIP_PARKING_BRAKE") or 0) > 0.5:
            data["parkBrk"] = True
        self._apply_ir_glass(data)
        self._fill_ewd_buffers(
            data,
            align_minutes=int(data.get("alignMinutes") or 0),
            aligning=bool(data.get("ir1Aligning") or data.get("ir2Aligning") or data.get("ir3Aligning")),
        )
        # keep latch from S_* edge above — do NOT re-read I_ECAM_ALL (Fenix auto flicker)

    def _patch_fast_lvars(self, base: dict, lvars) -> dict:
        data = dict(base)
        self._patch_fast_lvars_inplace(data, lvars)
        return data

    # Critical flight dynamics — refreshed every attitude tick (never 10s-stale)
    _AQ_CRITICAL = (
        "AIRSPEED_INDICATED",
        "INDICATED_ALTITUDE",
        "PLANE_HEADING_DEGREES_MAGNETIC",
    )
    # Secondary — rotate one per tick
    _AQ_ROTATE = (
        "PLANE_PITCH_DEGREES",
        "PLANE_BANK_DEGREES",
        "VERTICAL_SPEED",
    )

    def _aq_pull(self, aq, name, cache, force=False):
        """Pull one AQ var. Short TTL (never 10s). force=True → immediate re-read."""
        try:
            req = aq.find(name) if hasattr(aq, "find") else None
            if req is not None:
                # Keep short TTL — NEVER 10_000 (that caused multi-second IAS lag)
                try:
                    # 10 ms cache: time=0 blocked on a SimConnect round-trip per variable
                    req.time = 10 if force else 20
                    req.attemps = 1
                except Exception:
                    pass
                v = req.value
                if v is not None:
                    cache[name] = float(v)
                    return
            v = self._get(aq, name, None)
            if v is not None:
                cache[name] = float(v)
        except Exception:
            pass

    def _get_settable(self, name: str):
        """Cached settable Request for LVar / COM writes."""
        cache = getattr(self, "_settable", None)
        if cache is None:
            self._settable = {}
            cache = self._settable
        if name in cache:
            return cache[name]
        try:
            from SimConnect.RequestList import Request
            req = Request([name.encode(), b"Number"], self._sm, _time=10, _dec=name, _settable=True, _attemps=2)
            cache[name] = req
            return req
        except Exception as e:
            print(f"[rmp] settable fail {name}: {e}", flush=True)
            return None

    def _read_num(self, name: str, default: float = 0.0) -> float:
        try:
            if hasattr(self, "_lv_cache") and name in self._lv_cache:
                return float(self._lv_cache[name])
        except Exception:
            pass
        req = self._get_settable(name)
        if req is None:
            return default
        try:
            v = req.value
            return float(v) if v is not None else default
        except Exception:
            return default

    def _write_num(self, name: str, val: float) -> bool:
        req = self._get_settable(name)
        if req is None:
            return False
        try:
            req.value = float(val)
            if hasattr(self, "_lv_cache"):
                self._lv_cache[name] = float(val)
            return True
        except Exception as e:
            print(f"[rmp] write {name}={val}: {e}", flush=True)
            return False

    def _pulse_lvar(self, name: str, delta: float = 2.0) -> None:
        """Fenix momentary: bump LVar so cockpit logic sees a press."""
        cur = self._read_num(name, 0.0)
        self._write_num(name, cur + delta)

    def _inc_lvar(self, name: str, delta: float) -> None:
        # One step from the value Fenix currently has. A private counter
        # keeps climbing after Fenix stops at the band edge, and the next
        # turns do nothing until that debt is paid back.
        hold = getattr(self, "_enc_hold", None)
        if hold is None:
            self._enc_hold = {}
            hold = self._enc_hold
        now = time.monotonic()
        cache = getattr(self, "_lv_cache", None)
        held = hold.get(name)
        cur = None
        if held and now - held[0] < 0.2:
            cur = held[1]
        else:
            raw = cache.get(name) if isinstance(cache, dict) else None
            if raw is not None:
                try:
                    cur = float(raw)
                except (TypeError, ValueError):
                    cur = None
            if cur is None and held:
                cur = held[1]
            if cur is None:
                cur = 0.0
        nxt = float(cur) + float(delta)
        self._write_num(name, nxt)
        hold[name] = (now, nxt)

    def _rmp_step_ok(self, which: int, delta_hz: int) -> bool:
        cache = getattr(self, "_lv_cache", None)
        raw = cache.get(f"L:N_PED_RMP{which}_STDBY") if isinstance(cache, dict) else None
        mhz = self._mhz_from_any(raw)
        if mhz is None:
            return True
        hz = int(round(mhz * 1000))
        nxt = hz + int(delta_hz)
        return 118000 <= nxt <= 136990

    def _fire_event(self, key: str) -> None:
        if not getattr(self, "_ae", None):
            return
        try:
            ev = self._ae.find(key)
            if ev:
                ev()
        except Exception as e:
            print(f"[rmp] event {key}: {e}", flush=True)

    def _apply_rmp_cmd(self, cmd: dict[str, Any]) -> None:
        if str(cmd.get("act") or "") == "isis":
            key = str(cmd.get("key") or "")
            name = _ISIS_PULSE.get(key)
            if name:
                self._pulse_lvar(name, 2.0)
            if key == "baroEnc":
                try:
                    delta = float(cmd.get("value"))
                except (TypeError, ValueError):
                    delta = 0.0
                if delta in (1.0, -1.0):
                    self._inc_lvar("L:E_MIP_ISFD_BARO", delta)
            return
        if str(cmd.get("act") or "") == "ecp":
            name = _ECP_KEYS.get(str(cmd.get("key") or ""))
            if name:
                self._pulse_lvar(name, 2.0)
            bname = _ECP_BRT.get(str(cmd.get("key") or ""))
            if bname and cmd.get("value") is not None:
                try:
                    self._write_num(bname, max(0.0, min(1.0, float(cmd.get("value")))))
                except (TypeError, ValueError):
                    pass
            pname = _ECP_POS.get(str(cmd.get("key") or ""))
            if pname and cmd.get("value") is not None:
                try:
                    self._write_num(pname, float(max(0, min(2, int(round(float(cmd.get("value"))))))))
                except (TypeError, ValueError):
                    pass
            return
        if str(cmd.get("act") or "") == "efisR":
            key = str(cmd.get("key") or "")
            pulse = _EFIS_R_PULSE.get(key)
            if pulse:
                self._pulse_lvar(pulse, 2.0)
            pos = _EFIS_R_POS.get(key)
            if pos and cmd.get("value") is not None:
                name, lo, hi = pos
                try:
                    self._write_num(name, float(max(lo, min(hi, int(round(float(cmd.get("value"))))))))
                except (TypeError, ValueError):
                    pass
            if key == "BARO" and cmd.get("value") is not None:
                try:
                    delta = float(cmd.get("value"))
                except (TypeError, ValueError):
                    delta = 0.0
                if -3.0 <= delta <= 3.0 and delta != 0.0:
                    self._inc_lvar("L:E_FCU_EFIS2_BARO", delta)
            return
        which = 1 if int(cmd.get("rmp") or 1) != 2 else 2
        act = str(cmd.get("act") or "")
        mode = str(cmd.get("mode") or "").upper()
        # Fenix S_PED_* = momentary (+2), E_PED_* knobs = ±1; also fire COM events as fallback
        radio = {"VHF1": 1, "VHF2": 2, "VHF3": 3}.get(mode)
        if radio is None:
            radio = 1 if self._rmp_mode_from_lvars(which) == "VHF1" else (3 if self._rmp_mode_from_lvars(which) == "VHF3" else (2 if which == 2 else 1))
        com = {
            1: {
                "xfer": "COM_STBY_RADIO_SWAP",
                "mhz+": "COM_RADIO_WHOLE_INC",
                "mhz-": "COM_RADIO_WHOLE_DEC",
                "khz+": "COM_RADIO_FRACT_INC",
                "khz-": "COM_RADIO_FRACT_DEC",
            },
            2: {
                "xfer": "COM2_RADIO_SWAP",
                "mhz+": "COM2_RADIO_WHOLE_INC",
                "mhz-": "COM2_RADIO_WHOLE_DEC",
                "khz+": "COM2_RADIO_FRACT_INC",
                "khz-": "COM2_RADIO_FRACT_DEC",
            },
            3: {
                "xfer": "COM3_RADIO_SWAP",
                "mhz+": "COM3_RADIO_WHOLE_INC",
                "mhz-": "COM3_RADIO_WHOLE_DEC",
                "khz+": "COM3_RADIO_FRACT_INC",
                "khz-": "COM3_RADIO_FRACT_DEC",
            },
        }[radio]
        if act == "xfer":
            self._pulse_lvar(f"L:S_PED_RMP{which}_TRANSFER", 2.0)
            self._pulse_lvar(f"L:S_PED_RMP{which}_XFER", 2.0)
            self._fire_event(com["xfer"])
        elif act == "power":
            if cmd.get("value") is not None:
                try:
                    self._write_num(
                        f"L:S_PED_RMP{which}_POWER",
                        1.0 if float(cmd.get("value")) >= 0.5 else 0.0,
                    )
                except (TypeError, ValueError):
                    pass
            else:
                cur = self._read_num(f"L:S_PED_RMP{which}_POWER", 1.0)
                self._write_num(f"L:S_PED_RMP{which}_POWER", 0.0 if cur > 0.5 else 1.0)
        elif act == "mode" and mode:
            safe = "".join(c for c in mode if c.isalnum())
            if safe:
                self._pulse_lvar(f"L:S_PED_RMP{which}_{safe}", 2.0)
        elif act in ("mhz+", "mhz-"):
            direction = 1 if act == "mhz+" else -1
            if self._rmp_step_ok(which, 1000 * direction):
                self._inc_lvar(f"L:E_PED_RMP{which}_OUTER", float(direction))
        elif act in ("khz+", "khz-"):
            direction = 1 if act == "khz+" else -1
            if self._rmp_step_ok(which, 5 * direction):
                self._inc_lvar(f"L:E_PED_RMP{which}_INNER", float(direction))

    def _drain_rmp_cmds(self, lvars=None) -> None:
        with _rmp_cmd_lock:
            cmds = list(_rmp_cmd_q)
            _rmp_cmd_q.clear()
        enc = {"mhz": [], "khz": []}
        for cmd in cmds:
            act = str(cmd.get("act") or "")
            if act in ("mhz+", "mhz-"):
                enc["mhz"].append(cmd)
            elif act in ("khz+", "khz-"):
                enc["khz"].append(cmd)
            else:
                try:
                    self._apply_rmp_cmd(cmd)
                except Exception as e:
                    print(f"[rmp] cmd fail {cmd}: {e}", flush=True)
        keep = []
        for group in enc.values():
            if not group:
                continue
            newest = str(group[-1].get("act") or "")
            same = [c for c in group if str(c.get("act") or "") == newest]
            try:
                self._apply_rmp_cmd(same[0])
            except Exception as e:
                print(f"[rmp] cmd fail {same[0]}: {e}", flush=True)
            if len(same) > 1:
                keep.append(same[1])
        if keep:
            with _rmp_cmd_lock:
                _rmp_cmd_q[:0] = keep + list(_rmp_cmd_q)

    def _acp_prefix(self, which: int) -> str:
        return "ASP2" if int(which) == 2 else "ASP"

    def _apply_acp_cmd(self, cmd: dict[str, Any]) -> None:
        pref = self._acp_prefix(cmd.get("acp") or 1)
        act = str(cmd.get("act") or "")
        ch = str(cmd.get("ch") or "").upper()
        if ch and not all(c.isalnum() or c == "_" for c in ch):
            return
        if act == "tx" and ch:
            # Fenix momentary: bump, also write 1 (CAD-style)
            self._pulse_lvar(f"L:S_{pref}_{ch}_SEND", 2.0)
            self._write_num(f"L:S_{pref}_{ch}_SEND", 1.0)
        elif act == "latch" and ch:
            val = 1.0 if float(cmd.get("value") or 0) > 0.5 else 0.0
            self._write_num(f"L:S_{pref}_{ch}_REC_LATCH", val)
        elif act == "vol" and ch:
            try:
                v = max(0.0, min(1.0, float(cmd.get("value"))))
            except Exception:
                return
            self._write_num(f"L:A_{pref}_{ch}_VOLUME", v)
            if self._read_num(f"L:S_{pref}_{ch}_REC_LATCH", 0.0) < 0.5:
                self._write_num(f"L:S_{pref}_{ch}_REC_LATCH", 1.0)
        elif act == "intrad":
            try:
                pos = int(cmd.get("value"))
            except Exception:
                pos = 1
            if pos not in (0, 1, 2):
                pos = 1
            self._write_num(f"L:S_{pref}_INTRAD", float(pos))
        elif act == "voice":
            self._pulse_lvar(f"L:S_{pref}_VOICE", 2.0)
            self._write_num(f"L:S_{pref}_VOICE", 1.0)
        elif act == "reset":
            self._pulse_lvar(f"L:S_{pref}_RESET", 2.0)
            self._write_num(f"L:S_{pref}_RESET", 1.0)

    def _drain_acp_cmds(self) -> None:
        with _acp_cmd_lock:
            cmds = list(_acp_cmd_q)
            _acp_cmd_q.clear()
        for cmd in cmds:
            try:
                self._apply_acp_cmd(cmd)
            except Exception as e:
                print(f"[acp] cmd fail {cmd}: {e}", flush=True)

    def _pack_acp(self, which: int) -> dict[str, Any]:
        pref = self._acp_prefix(which)
        cache = getattr(self, "_lv_cache", {}) or {}
        channels: dict[str, Any] = {}
        tx = "VHF_1"
        for ch in _ACP_CHANS:
            latch = cache.get(f"L:S_{pref}_{ch}_REC_LATCH")
            vol = cache.get(f"L:A_{pref}_{ch}_VOLUME")
            ind = _ACP_REC_IND.get(ch, ch)
            rec = cache.get(f"L:I_{pref}_{ind}_REC")
            call = cache.get(f"L:I_{pref}_{ch}_CALL")
            lit = (rec is not None and float(rec) > 0.5) or (latch is not None and float(latch) > 0.5)
            channels[ch] = {
                "vol": float(vol) if vol is not None else 0.5,
                "latch": bool(lit),
                "call": bool(call is not None and float(call) > 0.5),
            }
        for ch in _ACP_TX:
            send = cache.get(f"L:I_{pref}_{ch}_SEND")
            if send is not None and float(send) > 0.5:
                tx = ch
                break
        intrad = cache.get(f"L:S_{pref}_INTRAD")
        voice = cache.get(f"L:I_{pref}_VOICE")
        return {
            "tx": tx,
            "intrad": int(float(intrad)) if intrad is not None else 1,
            "voice": bool(voice is not None and float(voice) > 0.5),
            "channels": channels,
        }

    def _mhz_from_any(self, v) -> float | None:
        if v is None:
            return None
        try:
            x = float(v)
        except Exception:
            return None
        # Fenix N_PED_RMP* often 121500 (= 121.500 MHz); SimConnect COM is already MHz
        if x > 1000:
            x = x / 1000.0
        if x < 100 or x > 150:
            return None
        return round(x, 3)

    def _rmp_mode_from_lvars(self, which: int) -> str:
        p = f"L:I_PED_RMP{which}_"
        if self._lv(None, p + "VHF1") > 0.5:
            return "VHF1"
        if self._lv(None, p + "VHF2") > 0.5:
            return "VHF2"
        if self._lv(None, p + "VHF3") > 0.5:
            return "VHF3"
        return "VHF1" if which == 1 else "VHF2"

    def _publish_aq_cache(self, data: dict) -> None:
        """Copy attitude thread cache into live dict (no SimConnect I/O)."""
        lock = getattr(self, "_aq_lock", None)
        if lock is not None:
            with lock:
                cache = dict(getattr(self, "_aq_cache", None) or {})
        else:
            cache = getattr(self, "_aq_cache", None) or {}
        try:
            if "AIRSPEED_INDICATED" in cache:
                data["ias"] = cache["AIRSPEED_INDICATED"]
            if "INDICATED_ALTITUDE" in cache:
                data["alt"] = cache["INDICATED_ALTITUDE"]
            if "VERTICAL_SPEED" in cache:
                data["vs"] = cache["VERTICAL_SPEED"]
            if "PLANE_HEADING_DEGREES_MAGNETIC" in cache:
                data["hdg"] = self._rad2deg(cache["PLANE_HEADING_DEGREES_MAGNETIC"]) % 360
            if "PLANE_PITCH_DEGREES" in cache:
                data["pitch"] = -self._rad2deg(cache["PLANE_PITCH_DEGREES"])
            if "PLANE_BANK_DEGREES" in cache:
                # Positive bank is a right wing down, same as the PFD horizon.
                data["bank"] = self._rad2deg(cache["PLANE_BANK_DEGREES"])
            if "AUTOPILOT_FLIGHT_DIRECTOR_PITCH" in cache and cache["AUTOPILOT_FLIGHT_DIRECTOR_PITCH"] is not None:
                data["fdPitch"] = float(cache["AUTOPILOT_FLIGHT_DIRECTOR_PITCH"])
            if "AUTOPILOT_FLIGHT_DIRECTOR_BANK" in cache and cache["AUTOPILOT_FLIGHT_DIRECTOR_BANK"] is not None:
                data["fdBank"] = float(cache["AUTOPILOT_FLIGHT_DIRECTOR_BANK"])
            if "RUDDER_POSITION" in cache and cache["RUDDER_POSITION"] is not None:
                data["rud"] = float(cache["RUDDER_POSITION"])
            if "RUDDER_PEDAL_POSITION" in cache and cache["RUDDER_PEDAL_POSITION"] is not None:
                data["rudderPedal"] = float(cache["RUDDER_PEDAL_POSITION"])
            _lv_ped = getattr(self, "_lv_cache", {}) or {}
            for _pn in ("L:N_FC_RUDDER_PEDAL", "L:N_FC_PEDAL_RUDDER_CAPT", "L:N_FC_PEDAL_RUDDER_FO"):
                if _lv_ped.get(_pn) is None:
                    continue
                try:
                    _pv = float(_lv_ped[_pn])
                except (TypeError, ValueError):
                    continue
                if abs(_pv) >= abs(float(data.get("rudderPedal") or 0)):
                    data["rudderPedal"] = _pv
            # additive: ND map center must update at attitude rate (was deep-only → lag)
            if "PLANE_LATITUDE" in cache and cache["PLANE_LATITUDE"] is not None:
                data["lat"] = float(cache["PLANE_LATITUDE"])
            if "PLANE_LONGITUDE" in cache and cache["PLANE_LONGITUDE"] is not None:
                data["lon"] = float(cache["PLANE_LONGITUDE"])
            if "GROUND_VELOCITY" in cache and cache["GROUND_VELOCITY"] is not None:
                ias_now = float(data.get("ias") or 0)
                data["gs"] = self._gs_knots(cache["GROUND_VELOCITY"], ias_now)
            if "GPS_GROUND_MAGNETIC_TRACK" in cache and cache["GPS_GROUND_MAGNETIC_TRACK"] is not None:
                data["track"] = self._rad2deg(cache["GPS_GROUND_MAGNETIC_TRACK"]) % 360
            if "SIM_ON_GROUND" in cache and cache["SIM_ON_GROUND"] is not None:
                data["onGround"] = float(cache["SIM_ON_GROUND"]) > 0.5
            if "ACCELERATION_BODY_Z" in cache and cache["ACCELERATION_BODY_Z"] is not None:
                data["accelZ"] = float(cache["ACCELERATION_BODY_Z"])
            if "AIRSPEED_TRUE" in cache and cache["AIRSPEED_TRUE"] is not None:
                data["tas"] = float(cache["AIRSPEED_TRUE"])
            if "AIRSPEED_MACH" in cache and cache["AIRSPEED_MACH"] is not None:
                data["mach"] = float(cache["AIRSPEED_MACH"])
            if "RADIO_HEIGHT" in cache and cache["RADIO_HEIGHT"] is not None:
                try:
                    _ra = max(0.0, float(cache["RADIO_HEIGHT"]))
                except Exception:
                    _ra = 0.0
                # RADIO_HEIGHT can freeze above the radio-altimeter range. Once the
                # baro altitude has moved and this value has not, follow geometric
                # AGL until the radio height itself starts changing again.
                _baro = float(data.get("alt") or 0)
                _prev_ra = getattr(self, "_ra_watch", None)
                _prev_baro = getattr(self, "_ra_baro", None)
                _stuck = (
                    _prev_ra is not None
                    and abs(_ra - _prev_ra) < 1.0
                    and _prev_baro is not None
                    and abs(_baro - _prev_baro) > 80.0
                )
                _agl = cache.get("PLANE_ALT_ABOVE_GROUND")
                try:
                    _agl = None if _agl is None else max(0.0, float(_agl))
                except Exception:
                    _agl = None
                if _agl is not None:
                    data["planeAgl"] = _agl
                if not _stuck:
                    self._ra_watch = _ra
                    self._ra_baro = _baro
                    if _agl is not None:
                        self._agl_watch = _agl
                else:
                    _prev_agl = getattr(self, "_agl_watch", None)
                    if (
                        _agl is not None
                        and _prev_agl is not None
                        and abs(_agl - _prev_agl) > 5.0
                    ):
                        _ra = _agl
                    if _agl is not None:
                        self._agl_watch = _agl
                _og = data.get("onGround")
                # Fenix leaves SIM ON GROUND at 0 on the pavement, and at 1 after liftoff.
                # Radio height settles it: under 12 ft and stopped is ground, above 50 ft is airborne.
                if _ra > 50.0:
                    data["onGround"] = False
                    _og = False
                elif (
                    not _og
                    and _ra < 12.0
                    and float(data.get("gs") or 0) < 3.0
                    and abs(float(data.get("vs") or 0)) < 200.0
                ):
                    data["onGround"] = True
                    _og = True
                    _ra = 0.0
                elif _og and _ra < 25.0:
                    _ra = 0.0
                data["radioAlt"] = _ra
            if self._fenix_dh_known():
                data["dh"] = self._fenix_dh(None, None)
            elif "DECISION_HEIGHT" in cache and cache["DECISION_HEIGHT"] is not None:
                try:
                    _dh = float(cache["DECISION_HEIGHT"])
                    if _dh >= 0:
                        data["dh"] = _dh
                except Exception:
                    pass
            if "AMBIENT_WIND_DIRECTION" in cache and cache["AMBIENT_WIND_DIRECTION"] is not None:
                data["windDir"] = float(cache["AMBIENT_WIND_DIRECTION"])
            if "AMBIENT_WIND_VELOCITY" in cache and cache["AMBIENT_WIND_VELOCITY"] is not None:
                data["windVel"] = float(cache["AMBIENT_WIND_VELOCITY"])
            if "PLANE_ALTITUDE" in cache and cache["PLANE_ALTITUDE"] is not None:
                data["planeAlt"] = float(cache["PLANE_ALTITUDE"])
            if "TURN_COORDINATOR_BALL" in cache and cache["TURN_COORDINATOR_BALL"] is not None:
                data["slip"] = float(cache["TURN_COORDINATOR_BALL"]) * 12.0
            elif "INCIDENCE_BETA" in cache and cache["INCIDENCE_BETA"] is not None:
                data["slip"] = self._rad2deg(cache["INCIDENCE_BETA"]) * 2.0
            if "OUTER_MARKER" in cache:
                data["markerOm"] = float(cache["OUTER_MARKER"] or 0) > 0.5
            if "MIDDLE_MARKER" in cache:
                data["markerMm"] = float(cache["MIDDLE_MARKER"] or 0) > 0.5
            if "INNER_MARKER" in cache:
                data["markerIm"] = float(cache["INNER_MARKER"] or 0) > 0.5
            if (data.get("gs") or 0) < 1 and data.get("hdg") is not None:
                data["track"] = data["hdg"]
            # additive FPV: FPA + drift angle (TRK − HDG)
            try:
                _vs = float(data.get("vs") or 0.0)
                _gs = float(data.get("gs") or 0.0)
                _ias = float(data.get("ias") or 0.0)
                _spd = _gs if _gs > 1.0 else max(30.0, _ias)
                data["fpa"] = math.degrees(math.atan2(_vs, _spd * 101.268))
                _trk = float(data.get("track") if data.get("track") is not None else (data.get("hdg") or 0.0))
                _hdg = float(data.get("hdg") or 0.0)
                _da = ((_trk - _hdg + 540.0) % 360.0) - 180.0
                data["drift"] = _da
            except Exception:
                pass
            # Engines / QNH / flaps — keep Upper ECAM + PFD baro live (not only deep 2s)
            sat_c = float(data.get("satC") or 15.0)
            lv = getattr(self, "_lv_cache", {}) or {}
            n1_1 = self._indicated_pct(lv.get("L:A320_Sound:ENG_1_N1"), cache.get("TURB_ENG_N1:1"))
            n1_2 = self._indicated_pct(lv.get("L:A320_Sound:ENG_2_N1"), cache.get("TURB_ENG_N1:2"))
            n2_1 = self._n2_indicated(lv.get("L:A320_Sound:ENG_1_N2"), cache.get("TURB_ENG_N2:1"))
            n2_2 = self._n2_indicated(lv.get("L:A320_Sound:ENG_2_N2"), cache.get("TURB_ENG_N2:2"))
            if "L:A320_Sound:ENG_1_N1" in lv or n1_1 > 0.05:
                data["n1_1"] = n1_1
            if "L:A320_Sound:ENG_2_N1" in lv or n1_2 > 0.05:
                data["n1_2"] = n1_2
            if "L:A320_Sound:ENG_1_N2" in lv or n2_1 > 0.05:
                data["n2_1"] = n2_1
            if "L:A320_Sound:ENG_2_N2" in lv or n2_2 > 0.05:
                data["n2_2"] = n2_2
            n1a = float(data.get("n1_1") or 0)
            n1b = float(data.get("n1_2") or 0)
            if "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:1" in cache:
                data["egt_1"] = self._egt_c(cache["GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:1"], n1a, sat_c)
            if "GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:2" in cache:
                data["egt_2"] = self._egt_c(cache["GENERAL_ENG_EXHAUST_GAS_TEMPERATURE:2"], n1b, sat_c)
            if "ENG_FUEL_FLOW_GPH:1" in cache:
                data["ff_1"] = gph_to_kgh(cache["ENG_FUEL_FLOW_GPH:1"]) if n1a > 15 else 0.0
            if "ENG_FUEL_FLOW_GPH:2" in cache:
                data["ff_2"] = gph_to_kgh(cache["ENG_FUEL_FLOW_GPH:2"]) if n1b > 15 else 0.0
            if "TURB_ENG_PRESSURE_RATIO:1" in cache:
                data["epr_1"] = float(cache["TURB_ENG_PRESSURE_RATIO:1"])
            if "TURB_ENG_PRESSURE_RATIO:2" in cache:
                data["epr_2"] = float(cache["TURB_ENG_PRESSURE_RATIO:2"])
            self._apply_fenix_engine(data)
            # additive live FOB kg (gallons×3.039 preferred; WEIGHT is pounds)
            fob_gal = cache.get("FUEL_TOTAL_QUANTITY")
            fob_lb = cache.get("FUEL_TOTAL_QUANTITY_WEIGHT")
            if fob_gal is not None and float(fob_gal) > 1.0:
                data["fobKg"] = round(float(fob_gal) * 3.039, 0)
            elif fob_lb is not None and float(fob_lb) > 0:
                data["fobKg"] = round(float(fob_lb) * 0.453592, 0)
            # Fenix EWD prints FOB in 10 kg steps.
            if data.get("fobKg"):
                data["fobKg"] = float(int(float(data["fobKg"]) // 10) * 10)
            if "TOTAL_WEIGHT" in cache and cache["TOTAL_WEIGHT"] is not None:
                data["gwKg"] = round(float(cache["TOTAL_WEIGHT"]) * 0.453592, 0)
            if "ZULU_TIME" in cache and cache["ZULU_TIME"] is not None:
                data["zuluSec"] = int(float(cache["ZULU_TIME"])) % 86400
            if "NAV_CDI:1" in cache:
                data["locDev"] = float(cache["NAV_CDI:1"])
            if "NAV_GSI:1" in cache:
                data["gsDev"] = float(cache["NAV_GSI:1"])
            if "NAV_HAS_LOCALIZER:1" in cache:
                data["hasLoc"] = float(cache["NAV_HAS_LOCALIZER:1"]) > 0.5
            if "NAV_HAS_GLIDE_SLOPE:1" in cache:
                data["hasGs"] = float(cache["NAV_HAS_GLIDE_SLOPE:1"]) > 0.5
            if "MAGVAR" in cache and cache["MAGVAR"] is not None:
                data["magVar"] = float(cache["MAGVAR"])
            if "NAV_RELATIVE_BEARING_TO_STATION:1" in cache:
                data["vor1RelBrg"] = float(cache["NAV_RELATIVE_BEARING_TO_STATION:1"] or 0)
            if "NAV_RELATIVE_BEARING_TO_STATION:2" in cache:
                data["vor2RelBrg"] = float(cache["NAV_RELATIVE_BEARING_TO_STATION:2"] or 0)
            if "ADF_RADIAL:1" in cache:
                data["adf1RelBrg"] = float(cache["ADF_RADIAL:1"] or 0)
            if "ADF_RADIAL:2" in cache:
                data["adf2RelBrg"] = float(cache["ADF_RADIAL:2"] or 0)
            if "NAV_HAS_NAV:1" in cache:
                data["vor1Has"] = float(cache["NAV_HAS_NAV:1"] or 0) > 0.5
            if "NAV_HAS_NAV:2" in cache:
                data["vor2Has"] = float(cache["NAV_HAS_NAV:2"] or 0) > 0.5
            if "NAV_DME:1" in cache:
                data["vor1Dme"] = float(cache["NAV_DME:1"] or 0)
            if "NAV_DME:2" in cache:
                data["vor2Dme"] = float(cache["NAV_DME:2"] or 0)
            if "NAV_ACTIVE_FREQUENCY:1" in cache:
                data["vor1Freq"] = float(cache["NAV_ACTIVE_FREQUENCY:1"] or 0)
            if "NAV_ACTIVE_FREQUENCY:2" in cache:
                data["vor2Freq"] = float(cache["NAV_ACTIVE_FREQUENCY:2"] or 0)
            if "FLAPS_HANDLE_INDEX" in cache:
                data["flapsHandle"] = int(cache["FLAPS_HANDLE_INDEX"])
            if "BRAKE_PARKING_POSITION" in cache or "BRAKE_PARKING_INDICATOR" in cache or "L:S_MIP_PARKING_BRAKE" in lv:
                data["parkBrk"] = (
                    float(cache.get("BRAKE_PARKING_POSITION") or 0) > 0.5
                    or float(cache.get("BRAKE_PARKING_INDICATOR") or 0) > 0.5
                    or float(lv.get("L:S_MIP_PARKING_BRAKE") or 0) > 0.5
                )
            # Lever: 0 retracted, 1 arm detent, 3 full. Pedals: 0 released.
            if lv.get("L:A_FC_SPEEDBRAKE") is not None:
                data["splrPos"] = float(lv["L:A_FC_SPEEDBRAKE"])
            if lv.get("L:A_FC_BRAKE_PEDAL_LEFT") is not None:
                data["brkPedL"] = float(lv["L:A_FC_BRAKE_PEDAL_LEFT"])
            if lv.get("L:A_FC_BRAKE_PEDAL_RIGHT") is not None:
                data["brkPedR"] = float(lv["L:A_FC_BRAKE_PEDAL_RIGHT"])
            def _stick_unit(raw):
                try:
                    v = float(raw)
                except (TypeError, ValueError):
                    return None
                a = abs(v)
                if a <= 1.5:
                    n = v
                elif a <= 160.0:
                    n = v / 100.0
                else:
                    n = v / 1000.0
                if n > 1.0:
                    return 1.0
                if n < -1.0:
                    return -1.0
                return n

            def _stick_axis(left_name, right_name):
                vals = []
                for nm in (left_name, right_name):
                    if lv.get(nm) is None:
                        continue
                    n = _stick_unit(lv[nm])
                    if n is not None:
                        vals.append(n)
                if not vals:
                    return None
                return max(vals, key=lambda n: abs(n))
            stick_pitch = _stick_axis("L:N_FC_SIDESTICK_CAPT_PITCH", "L:N_FC_SIDESTICK_FO_PITCH")
            stick_bank = _stick_axis("L:N_FC_SIDESTICK_CAPT_BANK", "L:N_FC_SIDESTICK_FO_BANK")
            _fg = getattr(self, "_fenix_eng", None) or {}
            _fr = _fg.get("aircraft.flightControls.rudder")
            _fn = None
            if _fr not in (None, ""):
                try:
                    _fv = float(_fr)
                except (TypeError, ValueError):
                    _fv = None
                if _fv is not None:
                    _fa = abs(_fv)
                    if _fa <= 1.5:
                        _fn = _fv
                    elif _fa <= 35.0:
                        _fn = _fv / 25.0
                    elif _fa <= 160.0:
                        _fn = _fv / 100.0
                    else:
                        _fn = _fv / 1000.0
                    if _fn > 1.0:
                        _fn = 1.0
                    elif _fn < -1.0:
                        _fn = -1.0
            if _fn is not None:
                _prev = getattr(self, "_rud_smooth", None)
                if _prev is None:
                    _prev = _fn
                _sm = _prev + (_fn - _prev) * 0.35
                self._rud_smooth = _sm
                data["rud"] = round(_sm, 3)
            if stick_pitch is not None:
                data["stickPitch"] = stick_pitch
            if stick_bank is not None:
                data["stickBank"] = stick_bank
            if lv.get("L:A_FC_ELEVATOR_TRIM") is not None:
                data["pitchTrim"] = float(lv["L:A_FC_ELEVATOR_TRIM"]) / 1000.0
            for key, name in (
                ("swAtt", "L:S_DISPLAY_ATT_HDG"),
                ("swAir", "L:S_DISPLAY_AIR_DATA"),
                ("swEis", "L:S_DISPLAY_EIS_DMC"),
                ("swXfr", "L:S_DISPLAY_ECAM_ND_XFR"),
            ):
                if lv.get(name) is not None:
                    data[key] = int(round(float(lv[name])))
            for key, name, lo, hi in (
                ("efisRMode", "L:S_FCU_EFIS2_ND_MODE", 0, 4),
                ("efisRZoom", "L:S_FCU_EFIS2_ND_ZOOM", 0, 5),
                ("efisRBaroMode", "L:S_FCU_EFIS2_BARO_MODE", 0, 1),
                ("efisRNav1", "L:S_FCU_EFIS2_NAV1", 0, 2),
                ("efisRNav2", "L:S_FCU_EFIS2_NAV2", 0, 2),
            ):
                if lv.get(name) is not None:
                    try:
                        data[key] = max(lo, min(hi, int(round(float(lv[name])))))
                    except (TypeError, ValueError):
                        pass
            for key, name in (
                ("efisRBaroHpa", "L:N_FCU_EFIS2_BARO_HPA"),
                ("efisRBaroInhg", "L:N_FCU_EFIS2_BARO_INHG"),
            ):
                if lv.get(name) is not None:
                    try:
                        data[key] = float(lv[name])
                    except (TypeError, ValueError):
                        pass
            std_n = lv.get("L:N_FCU_EFIS2_BARO_STD")
            std_s = lv.get("L:S_FCU_EFIS2_BARO_STD")
            if std_n is not None:
                data["efisRStd"] = 1.0 if float(std_n) > 0.5 else 0.0
            elif std_s is not None:
                data["efisRStd"] = 1.0 if float(std_s) > 0.5 else 0.0
            for key, name in (
                ("efisRFd", "L:I_FCU_EFIS2_FD"),
                ("efisRLs", "L:I_FCU_EFIS2_LS"),
                ("efisRCstr", "L:I_FCU_EFIS2_CSTR"),
                ("efisRWpt", "L:I_FCU_EFIS2_WPT"),
                ("efisRVord", "L:I_FCU_EFIS2_VORD"),
                ("efisRNdb", "L:I_FCU_EFIS2_NDB"),
                ("efisRArpt", "L:I_FCU_EFIS2_ARPT"),
            ):
                if lv.get(name) is not None:
                    data[key] = 1.0 if float(lv[name]) > 0.5 else 0.0
            for key, name in (
                ("elac1", "L:S_OH_FLT_CTL_ELAC_1"),
                ("elac2", "L:S_OH_FLT_CTL_ELAC_2"),
                ("sec1", "L:S_OH_FLT_CTL_SEC_1"),
                ("sec2", "L:S_OH_FLT_CTL_SEC_2"),
                ("sec3", "L:S_OH_FLT_CTL_SEC_3"),
            ):
                if lv.get(name) is not None:
                    data[key] = 1.0 if float(lv[name]) >= 0.5 else 0.0
            for key, name in (
                ("elac1Flt", "L:I_OH_FLT_CTL_ELAC_1_U"),
                ("elac2Flt", "L:I_OH_FLT_CTL_ELAC_2_U"),
                ("sec1Flt", "L:I_OH_FLT_CTL_SEC_1_U"),
                ("sec2Flt", "L:I_OH_FLT_CTL_SEC_2_U"),
                ("sec3Flt", "L:I_OH_FLT_CTL_SEC_3_U"),
            ):
                if lv.get(name) is not None:
                    data[key] = 1.0 if float(lv[name]) >= 0.5 else 0.0
            for key, name in (
                ("ac1V", "L:N_ELEC_VOLT_AC_1"),
                ("ac2V", "L:N_ELEC_VOLT_AC_2"),
                ("acEssV", "L:N_ELEC_VOLT_AC_ESS"),
            ):
                if lv.get(name) is not None:
                    try:
                        data[key] = float(lv[name])
                    except (TypeError, ValueError):
                        pass
            # Prefer Fenix OH LVars when present (AQ smoking often 0 while AUTO=1)
            if "L:S_OH_SIGNS" in lv:
                data["seatBelts"] = float(lv["L:S_OH_SIGNS"]) >= 0.5
            elif "CABIN_SEATBELTS_ALERT_SWITCH" in cache:
                data["seatBelts"] = float(cache["CABIN_SEATBELTS_ALERT_SWITCH"]) > 0.5
            if "L:S_OH_SIGNS_SMOKING" in lv:
                data["noSmoke"] = float(lv["L:S_OH_SIGNS_SMOKING"]) >= 0.5
            elif "CABIN_NO_SMOKING_ALERT_SWITCH" in cache:
                data["noSmoke"] = float(cache["CABIN_NO_SMOKING_ALERT_SWITCH"]) > 0.5
            if "SPOILERS_ARMED" in cache:
                data["splrsArm"] = float(cache["SPOILERS_ARMED"]) > 0.5
            if "GENERAL_ENG_THROTTLE_LEVER_POSITION:1" in cache:
                data["tla1"] = float(cache["GENERAL_ENG_THROTTLE_LEVER_POSITION:1"])
            if "GENERAL_ENG_THROTTLE_LEVER_POSITION:2" in cache:
                data["tla2"] = float(cache["GENERAL_ENG_THROTTLE_LEVER_POSITION:2"])
            # QNH: Fenix LVar first, then KOHLSMAN
            baro_hpa = lv.get("L:N_FCU_EFIS1_BARO_HPA")
            if baro_hpa is not None and 800.0 <= float(baro_hpa) <= 1100.0:
                data["qnh"] = float(baro_hpa)
            elif "KOHLSMAN_SETTING_MB" in cache:
                qnh = float(cache["KOHLSMAN_SETTING_MB"])
                if qnh > 2000:
                    qnh = qnh / 100.0
                if 800.0 <= qnh <= 1100.0:
                    data["qnh"] = qnh
            # COM radios
            for i, key in ((1, "vhf1"), (2, "vhf2"), (3, "vhf3")):
                a = self._mhz_from_any(cache.get(f"COM_ACTIVE_FREQUENCY:{i}"))
                s = self._mhz_from_any(cache.get(f"COM_STANDBY_FREQUENCY:{i}"))
                if a is not None:
                    data[f"{key}Active"] = a
                if s is not None:
                    data[f"{key}Stby"] = s
            # RMP face values / mode lamps from LVar cache
            cache_lv = getattr(self, "_lv_cache", {}) or {}
            for which, slot in ((1, "rmp1"), (2, "rmp2")):
                pwr_key = f"L:S_PED_RMP{which}_POWER"
                if pwr_key in cache_lv:
                    data[f"{slot}On"] = cache_lv[pwr_key] > 0.5
                else:
                    data[f"{slot}On"] = True if data.get("acLive") else data.get(f"{slot}On", True)
                data[f"{slot}Mode"] = self._rmp_mode_from_lvars(which)
                data[f"{slot}Sel"] = self._lv(None, f"L:I_PED_RMP{which}_SEL") > 0.5
                ra = self._mhz_from_any(cache_lv.get(f"L:N_PED_RMP{which}_ACTIVE"))
                rs = self._mhz_from_any(cache_lv.get(f"L:N_PED_RMP{which}_STDBY"))
                if ra is not None:
                    data[f"{slot}Active"] = ra
                if rs is not None:
                    data[f"{slot}Stby"] = rs
            # ACP / ASP
            try:
                data["acp1"] = self._pack_acp(1)
                data["acp2"] = self._pack_acp(2)
            except Exception:
                pass
        except Exception:
            pass

    def _merge_fast_min(self, aq, base: dict) -> dict:
        """Legacy helper — pull one secondary + publish cache."""
        if not hasattr(self, "_aq_cache"):
            self._aq_cache = {}
            self._aq_rot = 0
        name = self._AQ_ROTATE[self._aq_rot % len(self._AQ_ROTATE)]
        self._aq_rot += 1
        self._aq_pull(aq, name, self._aq_cache)
        self._publish_aq_cache(base)
        return base

    def _merge_fast(self, aq, base: dict) -> dict:
        """Full AQ overlay (used rarely / tests)."""
        data = dict(base)
        try:
            ias = self._get(aq, "AIRSPEED_INDICATED")
            tas = self._get(aq, "AIRSPEED_TRUE")
            gs = self._gs_knots(self._get(aq, "GROUND_VELOCITY"), ias)
            alt = self._get(aq, "INDICATED_ALTITUDE")
            vs = self._get(aq, "VERTICAL_SPEED")
            hdg = self._rad2deg(self._get(aq, "PLANE_HEADING_DEGREES_MAGNETIC")) % 360
            track = self._rad2deg(self._get(aq, "GPS_GROUND_MAGNETIC_TRACK")) % 360
            pitch = -self._rad2deg(self._get(aq, "PLANE_PITCH_DEGREES"))
            bank = self._rad2deg(self._get(aq, "PLANE_BANK_DEGREES"))
            lat = self._get(aq, "PLANE_LATITUDE")
            lon = self._get(aq, "PLANE_LONGITUDE")
            mach = self._get(aq, "AIRSPEED_MACH")
            radio_alt = self._radio_alt_ft(aq)
            on_ground = self._get(aq, "SIM_ON_GROUND") > 0.5
            wind_dir = self._get(aq, "AMBIENT_WIND_DIRECTION")
            wind_vel = self._get(aq, "AMBIENT_WIND_VELOCITY")
            data.update({
                "ias": ias, "tas": tas, "gs": gs, "alt": alt, "vs": vs, "mach": mach,
                "radioAlt": radio_alt, "pitch": pitch, "bank": bank, "hdg": hdg,
                "track": (hdg if gs < 1 else track),
                "lat": lat, "lon": lon, "onGround": on_ground,
                "windDir": wind_dir, "windVel": wind_vel,
            })
        except Exception:
            pass
        return data

    def _isis_frame(self, data: dict, hz, ac, now) -> bytes:
        """Attitude-sized packet. The full display packet was backing up on Wi-Fi."""
        isis = data.get("isis") if isinstance(data.get("isis"), dict) else {}
        body = {
            "connected": True,
            "error": "",
            "hz": hz,
            "aircraft": ac,
            "ts": now,
            "partial": True,
            "data": {
                "_srvTs": now,
                "pitch": data.get("pitch"),
                "bank": data.get("bank"),
                "ias": data.get("ias"),
                "attValid": data.get("attValid"),
                "isisAtt": data.get("isisAtt"),
                "ir1Aligning": data.get("ir1Aligning"),
                "extPwrPb": data.get("extPwrPb"),
                "extOnLamp": data.get("extOnLamp"),
                "extPwr": data.get("extPwr"),
                "apuGen": data.get("apuGen"),
                "gen1": data.get("gen1"),
                "gen2": data.get("gen2"),
                "bat1": data.get("bat1"),
                "bat2": data.get("bat2"),
                "panelIrsReady": data.get("panelIrsReady"),
                "selfTestToken": data.get("selfTestToken"),
                "qnh": data.get("qnh"),
                "std": data.get("std"),
                "baroStd": data.get("baroStd"),
                "isis": isis,
                "isisQnh": data.get("isisQnh"),
                "isisStd": data.get("isisStd"),
                "isisLs": data.get("isisLs"),
                "isisBugs": data.get("isisBugs"),
                "isisBrightness": data.get("isisBrightness"),
            },
        }
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    def _broadcast(self):
        payload = json.dumps(snapshot_live(), separators=(",", ":")).encode("utf-8")
        self._broadcast_raw(payload)

    def _broadcast_raw(self, payload: bytes, isis_payload: bytes | None = None):
        dead = []
        with _ws_clients_lock:
            # Several PCs, each with a full display set. Drop only a reconnect storm.
            if len(_ws_clients) > 32:
                drop = _ws_clients[:-32]
                _ws_clients[:] = _ws_clients[-32:]
                for c in drop:
                    try:
                        c.sock.close()
                    except Exception:
                        pass
            clients = list(_ws_clients)
        for c in clients:
            try:
                blob = isis_payload if (isis_payload is not None and str(c.du).lower() == "isis") else payload
                c.send_text(blob)
            except Exception:
                dead.append(c)
        if dead:
            with _ws_clients_lock:
                for c in dead:
                    if c in _ws_clients:
                        _ws_clients.remove(c)


def _attach_runway(snap: dict) -> None:
    """Add runway and remaining_distance from the live position. Never raises."""
    data = snap.get("data")
    if not isinstance(data, dict):
        return
    try:
        import runway_live
        runway_live.apply_runway(data)
    except Exception:
        data["runway"] = None
        data["remaining_distance"] = None


def snapshot_live(aircraft_filter: str | None = None) -> dict:
    # Never block HTTP forever if SimConnect thread stalls holding the lock
    if not _live_lock.acquire(timeout=0.4):
        return {
            "connected": False,
            "error": "live lock busy",
            "hz": 0,
            "aircraft": "unknown",
            "ts": time.time(),
            "data": {},
        }
    try:
        snap = dict(_live_state)
        snap["data"] = dict(_live_state.get("data") or {})
    finally:
        _live_lock.release()
    if aircraft_filter in ("fenix", "myown") and snap.get("connected"):
        # Always stream whatever is loaded; UI labels the selected mode
        snap["requested"] = aircraft_filter
    _attach_runway(snap)
    return snap


# --- minimal WebSocket (RFC6455 text frames) ---
class WsClient:
    def __init__(self, handler, du: str = "", ip: str = ""):
        self.handler = handler
        self.sock = handler.request
        self.du = str(du or "")
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        self.ip = _peer_ip(ip)
        self._lock = threading.Lock()

    def send_text(self, data: bytes):
        # single frame text; never block the SimConnect loop on slow browsers
        plen = len(data)
        header = bytearray([0x81])
        if plen < 126:
            header.append(plen)
        elif plen < 65536:
            header.append(126)
            header.extend(struct.pack("!H", plen))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", plen))
        payload = header + data
        with self._lock:
            try:
                self.sock.settimeout(0.0)
            except Exception:
                pass
            try:
                self.sock.sendall(payload)
            except (BlockingIOError, InterruptedError, TimeoutError):
                # Client still draining previous frame — drop this one
                return
            except OSError:
                raise

    def recv_loop(self):
        # Keep connection open; ignore client frames (ping/close)
        sock = self.sock
        sock.settimeout(60.0)
        while True:
            try:
                hdr = sock.recv(2)
                if not hdr or len(hdr) < 2:
                    break
                opcode = hdr[0] & 0x0F
                masked = (hdr[1] & 0x80) != 0
                plen = hdr[1] & 0x7F
                if plen == 126:
                    plen = struct.unpack("!H", sock.recv(2))[0]
                elif plen == 127:
                    plen = struct.unpack("!Q", sock.recv(8))[0]
                mask = sock.recv(4) if masked else b""
                payload = b""
                while len(payload) < plen:
                    chunk = sock.recv(plen - len(payload))
                    if not chunk:
                        break
                    payload += chunk
                if masked and mask:
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                if opcode == 0x8:  # close
                    break
                if opcode == 0x9:  # ping → pong
                    self._pong(payload)
            except Exception:
                break

    def _pong(self, payload: bytes):
        header = bytearray([0x8A, len(payload) & 0x7F])
        with self._lock:
            try:
                self.sock.sendall(header + payload)
            except Exception:
                pass


def _ws_accept_key(key: str) -> str:
    magic = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    dig = hashlib.sha1((key + magic).encode("utf-8")).digest()
    return base64.b64encode(dig).decode("ascii")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(TOOLS), **kwargs)

    def log_message(self, fmt, *args):
        # A closed console makes stderr.write raise. send_response logs before
        # the first byte, so that exception used to drop every /api/ reply.
        try:
            path = args[0] if args else ""
            if "/api/" in str(path) or "/ws/" in str(path):
                super().log_message(fmt, *args)
        except Exception:
            pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/live/rmp":
                return self._api_rmp_cmd()
            if parsed.path == "/api/live/acp":
                return self._api_acp_cmd()
            if parsed.path == "/api/live/ecp":
                return self._api_ecp_cmd()
            if parsed.path == "/api/live/efis-r":
                return self._api_efis_r_cmd()
            if parsed.path == "/api/live/presence":
                return self._api_presence()
            if parsed.path == "/api/traffic/network":
                body = self._read_json_body() or {}
                return self._json(200, _set_network_mode(str(body.get("mode") or "off")))
            if parsed.path == "/api/dcdu/logon":
                body = self._read_json_body() or {}
                return self._json(200, _dcdu_set_logon(
                    body.get("callsign"),
                    body.get("logon"),
                    body.get("network"),
                ))
            if parsed.path == "/api/dcdu/network":
                body = self._read_json_body() or {}
                return self._json(200, _dcdu_set_network(body.get("network") or body.get("mode")))
            if parsed.path == "/api/vraas/test":
                eng = _vraas_engine()
                if eng is None:
                    return self._json(200, {"ok": False, "error": "engine offline"})
                return self._json(200, eng.test_callout())
            if parsed.path == "/api/dcdu/test":
                body = self._read_json_body() or {}
                return self._json(200, _dcdu_test_set(bool(body.get("on"))))
            if parsed.path == "/api/dcdu/check":
                return self._json(200, _dcdu_check_now())
            if parsed.path == "/api/isis/press":
                return self._api_isis_press()
            if parsed.path == "/api/dcdu/reply":
                body = self._read_json_body() or {}
                try:
                    mid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    mid = 0
                return self._json(200, _dcdu_reply(mid, body.get("reply")))
            if parsed.path == "/graphql" or parsed.path.startswith("/graphql"):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                return self._proxy_fenix_gateway(self.path, body=raw, method="POST")
            if parsed.path.startswith("/fenix/"):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                return self._proxy_fenix_gateway(self.path, body=raw, method="POST")
            return self._json(404, {"error": "not found"})
        except Exception as e:
            try:
                return self._json(500, {"error": str(e)})
            except Exception:
                return None

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    def _api_isis_press(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        key = str(body.get("key") or "")
        if key not in _ISIS_PULSE and key != "baroEnc":
            return self._json(400, {"ok": False, "error": "key"})
        cmd = {"act": "isis", "key": key}
        if key == "baroEnc":
            try:
                delta = float(body.get("value"))
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "error": "value"})
            if delta not in (1.0, -1.0):
                return self._json(400, {"ok": False, "error": "value"})
            cmd["value"] = delta
        with _rmp_cmd_lock:
            if len(_rmp_cmd_q) < 64:
                _rmp_cmd_q.append(cmd)
        return self._json(200, {"ok": True})

    def _api_presence(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        role = str(body.get("role") or "").lower()
        if role not in ("sim", "captain", "fo"):
            return self._json(400, {"ok": False, "error": "role"})
        panels = []
        for item in body.get("panels") or []:
            du = str(item or "").lower()
            if du in _LINK_PANELS and du not in panels:
                panels.append(du)
        ip = _peer_ip(self.client_address[0] if self.client_address else "")
        with _seat_lock:
            _seat_book[role] = {
                "name": str(body.get("name") or "")[:40],
                "ip": ip,
                "panels": panels,
                "ts": time.time(),
            }
        return self._json(200, {"ok": True})

    def _api_rmp_cmd(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        act = str(body.get("act") or "")
        if not act:
            return self._json(400, {"ok": False, "error": "act required"})
        cmd = {
            "rmp": 1 if int(body.get("rmp") or 1) != 2 else 2,
            "act": act,
            "mode": str(body.get("mode") or ""),
        }
        if body.get("value") is not None:
            cmd["value"] = body.get("value")
        with _rmp_cmd_lock:
            if len(_rmp_cmd_q) < 64:
                _rmp_cmd_q.append(cmd)
        return self._json(200, {"ok": True, "queued": cmd})

    def _api_ecp_cmd(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        key = str(body.get("key") or "")
        if key not in _ECP_KEYS and key not in _ECP_BRT and key not in _ECP_POS:
            return self._json(400, {"ok": False, "error": "key"})
        cmd = {"act": "ecp", "key": key}
        if body.get("value") is not None:
            cmd["value"] = body.get("value")
        with _rmp_cmd_lock:
            if len(_rmp_cmd_q) < 64:
                _rmp_cmd_q.append(cmd)
        return self._json(200, {"ok": True, "queued": cmd})

    def _api_efis_r_cmd(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        key = str(body.get("key") or "")
        if key not in _EFIS_R_PULSE and key not in _EFIS_R_POS and key != "BARO":
            return self._json(400, {"ok": False, "error": "key"})
        cmd = {"act": "efisR", "key": key}
        if body.get("value") is not None:
            cmd["value"] = body.get("value")
        with _rmp_cmd_lock:
            if len(_rmp_cmd_q) < 64:
                _rmp_cmd_q.append(cmd)
        return self._json(200, {"ok": True, "queued": cmd})

    def _api_acp_cmd(self):
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad json"})
        act = str(body.get("act") or "")
        if not act:
            return self._json(400, {"ok": False, "error": "act required"})
        cmd = {
            "acp": 1 if int(body.get("acp") or 1) != 2 else 2,
            "act": act,
            "ch": str(body.get("ch") or ""),
            "value": body.get("value"),
        }
        with _acp_cmd_lock:
            if len(_acp_cmd_q) < 64:
                _acp_cmd_q.append(cmd)
        return self._json(200, {"ok": True, "queued": cmd})

    def _efb_index(self, fo: bool = False):
        """Live Fenix EFB shell under /efb/. Stale local index.html hashes make the tablet black."""
        text = ""
        try:
            with urllib.request.urlopen("http://127.0.0.1:8083/", timeout=8) as resp:
                text = resp.read().decode("utf-8", "replace")
        except Exception:
            # Offline fallback — may be outdated if Fenix rebuilt its bundles.
            for cand in (
                (TOOLS / "efb_fo" / "index.html") if fo else None,
                TOOLS / "efb" / "index.html",
            ):
                if cand is not None and cand.is_file():
                    text = cand.read_text(encoding="utf-8", errors="replace")
                    break
        if not text:
            return self._json(502, {"error": "Fenix EFB not reachable on :8083"})
        # Fenix serves at / with <base href="/">. Our window lives at /efb/.
        if re.search(r'<base\s+href=', text, flags=re.I):
            text = re.sub(
                r'(<base\s+href=")[^"]*(")',
                r'\1/efb/\2',
                text,
                count=1,
                flags=re.I,
            )
        else:
            text = text.replace("<head>", '<head><base href="/efb/">', 1)
            text = text.replace("<head ", '<head><base href="/efb/">', 1)
        if fo:
            text = re.sub(
                r"<title>[^<]*</title>",
                "<title>Fenix Display — EFB FO</title>",
                text,
                count=1,
                flags=re.I,
            )
            inject = (
                "<script>try{document.title=\"Fenix Display — EFB FO\";"
                "setInterval(function(){if(document.title.indexOf(\"EFB FO\")<0)"
                "document.title=\"Fenix Display — EFB FO\";},800);}catch(e){}</script>"
            )
            if "EFB FO\";setInterval" not in text:
                text = text.replace("</body>", inject + "</body>")
        else:
            # Keep a stable captain title for Edge window matching; FenixSim EFB still accepted.
            text = re.sub(
                r"<title>[^<]*</title>",
                "<title>Fenix Display — EFB Captain</title>",
                text,
                count=1,
                flags=re.I,
            )
        close = (
            '<button id="a320EfbClose" type="button" '
            'style="position:fixed;top:8px;right:8px;z-index:2147483647;padding:8px 14px;'
            'background:#101820;color:#fff;border:1px solid #8fd0ff;border-radius:6px;'
            'font:600 16px Segoe UI,sans-serif" '
            'onclick="window.close()">Schließen</button>'
        )
        if "a320EfbClose" not in text:
            text = text.replace("</body>", close + "</body>")
        # Mild MIP corner rounding when the Windows title bar is off.
        if "/du_mip.css" not in text:
            text = text.replace(
                "</head>",
                '<link rel="stylesheet" href="/du_mip.css"/>'
                '<script src="/du_mip.js"></script></head>',
                1,
            )
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _request_public_origin(self) -> str:
        """Origin the browser used to reach us (LAN IP on the Pi, 127.0.0.1 on the sim PC)."""
        host = (self.headers.get("Host") or "127.0.0.1:%d" % PORT).split(",")[0].strip()
        if not host:
            host = "127.0.0.1:%d" % PORT
        return "http://" + host

    def _proxy_fenix_efb(self, upstream_path: str):
        """Same Fenix EFB bytes. JS is rewritten so the tablet talks to :8765, not :8083."""
        url = "http://127.0.0.1:8083" + upstream_path
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                body = resp.read()
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
            low = (ctype or "").lower()
            if upstream_path.split("?", 1)[0].endswith(".js") or "javascript" in low:
                # Live Fenix builds force :8083 unless production. Our shell is on :8765, so
                # keep window.location.origin (works on the sim PC and on the Pi).
                origin = self._request_public_origin().encode("ascii", "ignore")
                body = body.replace(b"http://127.0.0.1:8083", origin)
                body = body.replace(b"http://localhost:8083", origin)
                # getHostUrl(): drop the ":8083" rewrite (no semicolon before closing brace)
                body = body.replace(
                    b'getHostUrl(){let S=window.location.origin;return r.N.production||(S=S.substring(0,S.lastIndexOf(":")),S+=":8083"),S}',
                    b"getHostUrl(){return window.location.origin}",
                )
                body = re.sub(
                    br"getHostUrl\(\)\{let S=window\.location\.origin;return [^}]+\}",
                    b"getHostUrl(){return window.location.origin}",
                    body,
                    count=1,
                )
                # backendUrl: drop y.port="8083"
                body = body.replace(
                    b'const y=new URL(window.location.origin);o.N.production||(y.port="8083"),this.backendUrl=y.origin+"/fenix"',
                    b'const y=new URL(window.location.origin);this.backendUrl=y.origin+"/fenix"',
                )
                body = body.replace(
                    b"const y=new URL(window.location.origin);o.N.production||(y.port=\"8083\"),this.backendUrl=y.origin+\"/fenix\"",
                    b"const y=new URL(window.location.origin);this.backendUrl=y.origin+\"/fenix\"",
                )
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            return self._json(502, {"error": str(exc), "url": url})

    def _proxy_fenix_gateway(self, upstream_path: str, body: bytes | None = None, method: str = "GET"):
        """Forward EFB GraphQL /fenix API calls to the live Fenix gateway on :8083."""
        url = "http://127.0.0.1:8083" + upstream_path
        try:
            req = urllib.request.Request(url, data=body, method=method)
            ctype = self.headers.get("Content-Type")
            if ctype:
                req.add_header("Content-Type", ctype)
            accept = self.headers.get("Accept")
            if accept:
                req.add_header("Accept", accept)
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = resp.read()
                out_type = resp.headers.get("Content-Type", "application/json")
                code = getattr(resp, "status", None) or resp.getcode() or 200
            self.send_response(int(code))
            self.send_header("Content-Type", out_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            self.send_response(int(exc.code or 502))
            self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)
        except Exception as exc:
            return self._json(502, {"error": str(exc), "url": url})

    def _ws_proxy_fenix_graphql(self):
        """Tunnel the EFB GraphQL websocket to Fenix :8083 (subscriptions)."""
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "Missing Sec-WebSocket-Key")
            return
        accept = _ws_accept_key(key)
        upstream = None
        try:
            upstream = socket.create_connection(("127.0.0.1", 8083), 8.0)
            upstream.settimeout(30.0)
            path = self.path or "/graphql"
            req = (
                "GET %s HTTP/1.1\r\n"
                "Host: 127.0.0.1:8083\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Key: %s\r\n"
                "Sec-WebSocket-Version: 13\r\n"
            ) % (path, key)
            proto = self.headers.get("Sec-WebSocket-Protocol")
            if proto:
                req += "Sec-WebSocket-Protocol: %s\r\n" % proto
            req += "\r\n"
            upstream.sendall(req.encode("ascii"))
            # Read upstream handshake
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = upstream.recv(1024)
                if not chunk:
                    break
                buf += chunk
            head = buf.split(b"\r\n\r\n", 1)[0].decode("latin1", "replace")
            if "101" not in head.split("\r\n", 1)[0]:
                self.send_error(502, "Fenix GraphQL websocket refused")
                return
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept)
            if proto:
                self.send_header("Sec-WebSocket-Protocol", proto.split(",")[0].strip())
            self.end_headers()
            client = self.connection
            client.settimeout(30.0)
            upstream.setblocking(False)
            client.setblocking(False)
            # leftover after headers from upstream handshake
            leftover = buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""
            if leftover:
                client.sendall(leftover)
            while True:
                r, _, x = select.select([client, upstream], [], [client, upstream], 30.0)
                if x:
                    break
                if not r:
                    continue
                if client in r:
                    data = client.recv(65536)
                    if not data:
                        break
                    upstream.sendall(data)
                if upstream in r:
                    data = upstream.recv(65536)
                    if not data:
                        break
                    client.sendall(data)
        except Exception:
            try:
                self.send_error(502, "Fenix GraphQL websocket failed")
            except Exception:
                pass
        finally:
            try:
                if upstream is not None:
                    upstream.close()
            except Exception:
                pass

    def do_GET(self):
        parsed = urlparse(self.path)
        try:
            query = ("?" + parsed.query) if parsed.query else ""
            # EFB live data: GraphQL (+ websocket) and /fenix/* API must hit Fenix :8083.
            if parsed.path == "/graphql" or parsed.path.startswith("/graphql"):
                if (self.headers.get("Upgrade") or "").lower() == "websocket":
                    return self._ws_proxy_fenix_graphql()
                return self._proxy_fenix_gateway(self.path, method="GET")
            # /efb/index.html leaves Angular on an unknown route and the tablet stays black.
            if parsed.path in ("/efb", "/efb/index.html"):
                self.send_response(302)
                self.send_header("Location", "/efb/" + query)
                self.end_headers()
                return
            if parsed.path == "/efb/":
                from urllib.parse import parse_qs
                qs = parse_qs(parsed.query or "")
                fo = str((qs.get("fo") or [""])[0]).lower() in ("1", "true", "fo", "yes")
                return self._efb_index(fo=fo)
            if parsed.path.startswith("/efb/"):
                rel = parsed.path[len("/efb/"):]
                root = (TOOLS / "efb").resolve()
                local = (root / rel).resolve()
                inside = root == local or root in local.parents
                if inside and local.is_file() and local.suffix.lower() not in (".js", ".mjs"):
                    return self._serve_file(local)
                elif "." in rel.rsplit("/", 1)[-1]:
                    return self._proxy_fenix_efb("/" + rel + query)
                else:
                    from urllib.parse import parse_qs
                    qs = parse_qs(parsed.query or "")
                    fo = str((qs.get("fo") or [""])[0]).lower() in ("1", "true", "fo", "yes")
                    return self._efb_index(fo=fo)
            if parsed.path.startswith("/assets/"):
                return self._proxy_fenix_efb(self.path)
            if parsed.path == "/ws/live" or parsed.path.startswith("/ws/live"):
                return self._ws_live(parsed)
            if parsed.path.startswith("/api/"):
                return self._api(parsed)
            if parsed.path.startswith("/fenix/"):
                # Prefer the live Fenix EFB gateway (simbrief etc.). Fall back to local HTML.
                try:
                    return self._proxy_fenix_gateway(self.path, method="GET")
                except Exception:
                    return self._fenix(parsed.path)
            if parsed.path == "/fenix":
                return self._fenix(parsed.path)
            # Reference photos the desktop displays still request.
            if parsed.path.startswith("/Pages/VCockpit/Instruments/MyOwnA320/"):
                rel = parsed.path[len("/Pages/VCockpit/Instruments/MyOwnA320/"):].split("?", 1)[0]
                ref = {
                    "PFD/noir_ref.png": TOOLS / "pfd" / "noir_ref.png",
                    "PFD/irs_ai_ref.png": TOOLS / "pfd" / "irs_ai_ref.png",
                    "PFD/irs_ref.jpg": TOOLS / "pfd" / "irs_ref.jpg",
                    "ND/noir_ref.png": TOOLS / "nd" / "noir_ref.png",
                }.get(rel.replace("\\", "/"))
                if ref is not None and ref.is_file():
                    return self._serve_file(ref)
            if parsed.path.startswith("/Fonts/"):
                rel = parsed.path[len("/Fonts/"):]
                target = TOOLS / "Fonts" / rel
                if target.is_file():
                    return self._serve_file(target)
            return super().do_GET()
        except Exception as e:
            try:
                return self._json(500, {"error": str(e)})
            except Exception:
                return None

    def _ws_live(self, parsed):
        if self.headers.get("Upgrade", "").lower() != "websocket":
            # browser opened as HTTP — return status
            return self._json(200, snapshot_live())
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "Missing Sec-WebSocket-Key")
            return
        accept = _ws_accept_key(key)
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        qs = parse_qs(parsed.query or "")
        du = (qs.get("du") or [""])[0]
        ip = self.client_address[0] if self.client_address else ""
        client = WsClient(self, du=du, ip=ip)
        with _ws_clients_lock:
            _ws_clients.append(client)
        try:
            client.send_text(json.dumps(snapshot_live()).encode("utf-8"))
            client.recv_loop()
        finally:
            with _ws_clients_lock:
                if client in _ws_clients:
                    _ws_clients.remove(client)

    def _fenix(self, path: str):
        if not FENIX_ROOT.exists():
            return self._json(503, {"error": "Display fenix folder not found", "path": str(FENIX_ROOT)})
        rel = path[len("/fenix"):].lstrip("/")
        if not rel:
            return self._json(200, {"ok": True, "root": str(FENIX_ROOT)})
        target = (FENIX_ROOT / rel).resolve()
        try:
            target.relative_to(FENIX_ROOT.resolve())
        except ValueError:
            return self._json(403, {"error": "forbidden"})
        if target.is_dir():
            for name in ("pfd.html", "nd.html", "mcdu.html", "ECAM.html", "PFD.html", "ND.html", "index.html"):
                cand = target / name
                if cand.is_file():
                    target = cand
                    break
            else:
                files = sorted([p.name for p in target.iterdir() if p.is_file()])[:40]
                dirs = sorted([p.name for p in target.iterdir() if p.is_dir()])[:40]
                return self._json(200, {"dir": rel, "files": files, "dirs": dirs})
        if target.is_file():
            return self._serve_file(target)
        return self._json(404, {"error": "fenix file not found", "path": rel})

    def _serve_file(self, path: Path):
        import mimetypes
        data = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if path.suffix.lower() in (".html", ".htm"):
            ctype = "text/html; charset=utf-8"
        elif path.suffix.lower() == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif path.suffix.lower() == ".css":
            ctype = "text/css; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api(self, parsed):
        qs = parse_qs(parsed.query)
        path = parsed.path

        if path == "/api/live/ndcheck":
            # additive: quick verify GS/TAS/wind/WXR/TCAS for ND sync debugging
            d = snapshot_live().get("data") or {}
            cache = {}
            try:
                st = globals().get("_STREAMER")
                if st is not None:
                    cache = getattr(st, "_lv_cache", {}) or {}
            except Exception:
                pass
            keys = (
                "L:S_WR_SYS", "L:I_FCU_EFIS1_WXR", "L:I_ND_WXR", "L:S_WR_AUTO", "L:B_WR_AUTO",
                "L:B_WR_ON", "L:S_XPDR_MODE", "L:S_XPDR_OPERATION", "L:S_XPDR_ALTREPORTING",
            )
            raw = {k: cache.get(k) for k in keys}
            return self._json(200, {
                "ok": True,
                "gs": d.get("gs"), "tas": d.get("tas"),
                "windDir": d.get("windDir"), "windVel": d.get("windVel"),
                "wxrSys": d.get("wxrSys"), "ndWxr": d.get("ndWxr"), "wxrAuto": d.get("wxrAuto"),
                "taOnly": d.get("taOnly"), "xpdrMode": d.get("xpdrMode"),
                "fpCount": d.get("fpCount"), "attValid": d.get("attValid"),
                "lvars": raw,
                "expectNd": {
                    "tasText": "---" if float(d.get("tas") or 0) < 65 else "digits",
                    "toHeader": "PPOS" if int(d.get("fpCount") or 0) <= 0 else "TO-wpt",
                    "windText": "---°/--" if float(d.get("windVel") or 0) < 2 else "dir/spd",
                    "buildMark": "ND-B28",
                },
            })
        if path == "/api/live/links":
            return self._json(200, _link_snapshot())

        if path == "/api/live/status":
            snap = snapshot_live()
            stamp_path = Path(__file__).resolve().parents[1] / "launcher" / "build_stamp.txt"
            try:
                build = stamp_path.read_text(encoding="utf-8").strip()
            except Exception:
                build = ""
            return self._json(200, {
                "ok": True,
                "connected": snap.get("connected"),
                "hz": snap.get("hz"),
                "aircraft": snap.get("aircraft"),
                "title": snap.get("title", ""),
                "error": snap.get("error", ""),
                "clients": len(_ws_clients),
                "lan": [f"http://{ip}:{PORT}" for ip in _lan_ipv4()],
                "build": build,
            })

        if path == "/api/traffic/network":
            return self._json(200, _net_status_now())
        if path == "/api/dcdu":
            return self._json(200, _dcdu_public())
        if path == "/api/vraas":
            return self._json(200, _vraas_public())
        if path == "/api/net/clients":
            return self._json(200, _net_clients_public())
        if path == "/api/live/state":
            return self._json(200, snapshot_live(qs.get("aircraft", [None])[0]))

        if path == "/api/debug/lvars":
            snap = snapshot_live()
            filt = (qs.get("q", [""])[0] or "ALIGN|ADIRS|IR|EXT").upper()
            import re as _re
            rx = _re.compile(filt)
            cache = {}
            br = globals().get("_STREAMER")
            if br is not None and hasattr(br, "_lv_cache"):
                for k, val in list(br._lv_cache.items()):
                    if rx.search(str(k).upper()):
                        cache[k] = val
            return self._json(200, {
                "ok": True,
                "filter": filt,
                "count": len(cache),
                "lvars": cache,
                "alignLeftMs": (snap.get("data") or {}).get("alignLeftMs"),
                "alignMinutes": (snap.get("data") or {}).get("alignMinutes"),
                "irAligning": {
                    "1": (snap.get("data") or {}).get("ir1Aligning"),
                    "2": (snap.get("data") or {}).get("ir2Aligning"),
                    "3": (snap.get("data") or {}).get("ir3Aligning"),
                },
            })

        if path == "/api/debug/pulse_ir_align":
            # OFF ≥10s → NAV so Fenix + our edge timer start together
            br = globals().get("_STREAMER")
            if br is None or not hasattr(br, "_write_num"):
                return self._json(503, {"ok": False, "error": "streamer not ready"})
            def _do():
                for n in ("L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE"):
                    br._write_num(n, 0.0)
                time.sleep(12.0)
                for n in ("L:S_OH_NAV_IR1_MODE", "L:S_OH_NAV_IR2_MODE", "L:S_OH_NAV_IR3_MODE"):
                    br._write_num(n, 1.0)
            threading.Thread(target=_do, daemon=True, name="pulse-ir-align").start()
            return self._json(200, {"ok": True, "msg": "IR OFF→NAV in ~12s"})

        if path == "/api/debug/pulse_ext":
            br = globals().get("_STREAMER")
            if br is None or not hasattr(br, "_pulse_lvar"):
                return self._json(503, {"ok": False, "error": "streamer not ready"})
            br._pulse_lvar("L:S_OH_ELEC_EXT_PWR", 2.0)
            return self._json(200, {"ok": True, "msg": "EXT PWR pulsed"})

        if path == "/api/metar":
            icao = (qs.get("icao", [""])[0] or "").strip().upper()
            if len(icao) != 4:
                return self._json(400, {"error": "icao required"})
            try:
                url = f"https://aviationweather.gov/api/data/metar?ids={icao}&format=json"
                with urllib.request.urlopen(url, timeout=8) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                if isinstance(raw, list) and raw:
                    return self._json(200, {"icao": icao, "raw": raw[0].get("rawOb") or raw[0].get("raw_text") or str(raw[0]), "data": raw[0]})
                return self._json(200, {"icao": icao, "raw": "METAR NOT AVAILABLE", "data": None})
            except Exception as e:
                return self._json(502, {"icao": icao, "raw": f"METAR ERROR {e}", "error": str(e)})

        if path == "/api/navdata/runways":
            if not AIRAC_DB.exists():
                return self._json(503, {"error": "AIRAC DB missing"})
            icao = (qs.get("icao", [""])[0] or "").strip().upper()
            con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
            cur = con.cursor()
            # OurAirports schema may or may not have runways table
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            rwy = []
            if "runways" in tables:
                for row in cur.execute(
                    "SELECT le_ident, he_ident, length_ft, le_heading_degT, he_heading_degT FROM runways WHERE airport_ident=? LIMIT 40",
                    (icao,),
                ):
                    le, he, length, leh, heh = row
                    if le:
                        rwy.append({"ident": le, "length_ft": length, "hdg": leh, "end": "le"})
                    if he:
                        rwy.append({"ident": he, "length_ft": length, "hdg": heh, "end": "he"})
            con.close()
            # Fallback synthetic if no runway table
            if not rwy:
                rwy = [
                    {"ident": "14", "length_ft": 10827, "hdg": 137, "end": "le"},
                    {"ident": "32", "length_ft": 10827, "hdg": 317, "end": "he"},
                    {"ident": "16", "length_ft": 10827, "hdg": 155, "end": "le"},
                    {"ident": "34", "length_ft": 10827, "hdg": 335, "end": "he"},
                ]
            return self._json(200, {"icao": icao, "runways": rwy})

        if path == "/api/navdata/status":
            ok = AIRAC_DB.exists()
            counts = {"airports": 0, "navaids": 0}
            if ok:
                con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
                cur = con.cursor()
                counts["airports"] = cur.execute("SELECT COUNT(*) FROM airports").fetchone()[0]
                counts["navaids"] = cur.execute("SELECT COUNT(*) FROM navaids").fetchone()[0]
                con.close()
            return self._json(200, {"ok": ok, "db": str(AIRAC_DB), "source": "OurAirports", **counts})

        if path == "/api/navdata/nearby":
            if not AIRAC_DB.exists():
                return self._json(503, {"error": "AIRAC DB missing — run tools/server/setup_airac.py"})
            try:
                lat = float(qs.get("lat", ["47.45"])[0])
                lon = float(qs.get("lon", ["8.55"])[0])
                rng = float(qs.get("range", ["80"])[0])
            except ValueError:
                return self._json(400, {"error": "bad params"})
            dlat = rng / 60.0 * 1.15
            dlon = rng / (60.0 * max(0.2, math.cos(math.radians(lat)))) * 1.15
            con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
            cur = con.cursor()
            apts = []
            for icao, name, alat, alon, elev, typ in cur.execute(
                "SELECT icao,name,lat,lon,elev_ft,type FROM airports WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
            ):
                dist = haversine_nm(lat, lon, alat, alon)
                if dist > rng:
                    continue
                kind = (typ or "").lower()
                if "closed" in kind:
                    continue
                heli = "heli" in kind or "sea" in kind
                # Same density as the Fenix ND: grass/helipads only on the short ranges.
                if rng >= 160 and "large" not in kind:
                    continue
                if rng >= 80 and "large" not in kind and "medium" not in kind:
                    continue
                if rng > 20 and heli:
                    continue
                apts.append({"icao": icao, "name": name, "lat": alat, "lon": alon, "elev": elev, "type": typ, "dist": round(dist, 1)})
            apts.sort(key=lambda x: x["dist"])
            vors, ndbs = [], []
            for ident, name, typ, nlat, nlon, freq in cur.execute(
                "SELECT ident,name,type,lat,lon,freq FROM navaids WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
            ):
                dist = haversine_nm(lat, lon, nlat, nlon)
                if dist > rng:
                    continue
                item = {"icao": ident, "name": name, "lat": nlat, "lon": nlon, "freq": freq, "type": typ, "dist": round(dist, 1)}
                if "NDB" in typ:
                    ndbs.append(item)
                else:
                    vors.append(item)
            vors.sort(key=lambda x: x["dist"])
            ndbs.sort(key=lambda x: x["dist"])
            con.close()
            # additive: synthesize runway thresholds from airport + heading for RAAS
            def _rwy_pair(alat, alon, hdg_deg, length_ft, ident, apt):
                half_nm = max(0.2, (float(length_ft or 8000) / 6076.12) * 0.5)
                rad = math.radians(float(hdg_deg or 0))
                dlat = (half_nm / 60.0) * math.cos(rad)
                dlon = (half_nm / (60.0 * max(0.2, math.cos(math.radians(alat))))) * math.sin(rad)
                thr_lat, thr_lon = alat - dlat, alon - dlon
                end_lat, end_lon = alat + dlat, alon + dlon
                return {
                    "ident": str(ident), "airport": apt, "icao": apt,
                    "lat": thr_lat, "lon": thr_lon, "thrLat": thr_lat, "thrLon": thr_lon,
                    "endLat": end_lat, "endLon": end_lon, "end_lat": end_lat, "end_lon": end_lon,
                    "hdg": hdg_deg, "length_ft": length_ft,
                    "dist": round(haversine_nm(lat, lon, thr_lat, thr_lon), 2),
                }
            runways = []
            for ap in apts[:8]:
                icao = ap.get("icao") or ""
                alat, alon = float(ap["lat"]), float(ap["lon"])
                # LSZH-accurate defaults; other airports get a generic pair
                if icao == "LSZH":
                    specs = (("14", 137, 10827), ("32", 317, 10827), ("16", 155, 10827), ("34", 335, 10827),
                             ("10", 100, 8200), ("28", 280, 8200))
                else:
                    specs = (("09", 90, 9000), ("27", 270, 9000), ("18", 180, 8000), ("36", 360, 8000))
                for ident, hdg, length in specs:
                    runways.append(_rwy_pair(alat, alon, hdg, length, ident, icao))
            runways.sort(key=lambda x: x["dist"])
            return self._json(200, {
                "airports": apts[:40], "vors": vors[:30], "ndbs": ndbs[:20], "wpts": [],
                "runways": runways[:24],
                "center": {"lat": lat, "lon": lon, "range": rng}
            })

        if path == "/api/navdata/search":
            if not AIRAC_DB.exists():
                return self._json(503, {"error": "AIRAC DB missing"})
            ident = (qs.get("ident", [""])[0] or "").strip().upper()
            if len(ident) < 2:
                return self._json(400, {"error": "ident too short"})
            con = sqlite3.connect(f"file:{AIRAC_DB}?mode=ro", uri=True)
            cur = con.cursor()
            results = []
            for icao, name, alat, alon, elev, typ in cur.execute(
                "SELECT icao,name,lat,lon,elev_ft,type FROM airports WHERE icao LIKE ? LIMIT 30",
                (ident + "%",),
            ):
                results.append({"kind": "airport", "icao": icao, "name": name, "lat": alat, "lon": alon, "type": typ, "elev": elev})
            for nident, name, typ, nlat, nlon, freq in cur.execute(
                "SELECT ident,name,type,lat,lon,freq FROM navaids WHERE ident LIKE ? LIMIT 30",
                (ident + "%",),
            ):
                results.append({"kind": "navaid", "icao": nident, "name": name, "lat": nlat, "lon": nlon, "type": typ, "freq": freq})
            con.close()
            return self._json(200, {"query": ident, "results": results})

        if path == "/api/updater/check":
            try:
                import sys
                sys.path.insert(0, str(TOOLS / "launcher"))
                import updater
                return self._json(200, updater.check_latest())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})

        if path == "/api/wxr/rainviewer":
            try:
                with urllib.request.urlopen("https://api.rainviewer.com/public/weather-maps.json", timeout=8) as resp:
                    data = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                return self._json(502, {"error": str(e), "fallback": "synthetic"})
            return

        if path == "/api/wxr/cells":
            return self._json(200, {"cells": _wxr_now(), "source": "msfs"})

        return self._json(404, {"error": "unknown api"})


_STREAMER = None


class PreviewHTTPServer(ThreadingHTTPServer):
    """One listener on 8765. A second start fails while the first is still listening."""

    allow_reuse_address = False


def _repair_stdio() -> None:
    """A closed console turns stderr.write into an exception and drops the HTTP reply."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            if stream is None or getattr(stream, "closed", False):
                raise OSError("closed")
            stream.write("")
            stream.flush()
        except Exception:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8", errors="replace"))


class TrafficPoller(threading.Thread):
    """Other aircraft from the simulator: position, altitude, vertical speed."""

    def __init__(self):
        super().__init__(name="TrafficPoller", daemon=True)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self._serve()
            except Exception as exc:
                print("[traffic] %s" % exc, flush=True)
                self._stop.wait(2.0)

    def _serve(self):
        from ctypes import POINTER, c_double, c_float, cast
        from SimConnect import SimConnect
        from SimConnect.Constants import SIMCONNECT_UNUSED
        from SimConnect.Enum import (
            SIMCONNECT_DATATYPE,
            SIMCONNECT_RECV_ID,
            SIMCONNECT_RECV_SIMOBJECT_DATA_BYTYPE,
            SIMCONNECT_SIMOBJECT_TYPE,
        )

        found: list = []
        lock = threading.Lock()
        expect = {"n": 0}

        class _TrafficSim(SimConnect):
            def my_dispatch_proc(self, pData, cbData, pContext):
                try:
                    if pData.contents.dwID != SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_SIMOBJECT_DATA_BYTYPE:
                        return SimConnect.my_dispatch_proc(self, pData, cbData, pContext)
                    obj = cast(pData, POINTER(SIMCONNECT_RECV_SIMOBJECT_DATA_BYTYPE)).contents
                    if int(obj.dwRequestID) != getattr(self, "_treq", -1):
                        return 0
                    if int(obj.dwObjectID) == 0:
                        expect["n"] = int(obj.dwoutof)
                        return 0
                    n = int(obj.dwDefineCount)
                    if n <= 0:
                        return 0
                    n = min(len(fields), n)
                    vals = cast(obj.dwData, POINTER(c_double * n)).contents
                    row = [float(vals[i]) for i in range(n)]
                    with lock:
                        found.append(row)
                        expect["n"] = int(obj.dwoutof)
                except Exception:
                    return 0
                return 0

        sm = _TrafficSim()
        def_id = sm.new_def_id()
        fields: list[str] = []
        for datum, unit in (
            (b"PLANE LATITUDE", b"degrees"),
            (b"PLANE LONGITUDE", b"degrees"),
            (b"PLANE ALTITUDE", b"feet"),
            (b"VERTICAL SPEED", b"feet per minute"),
            (b"SIM ON GROUND", b"bool"),
            (b"PLANE ALT ABOVE GROUND", b"feet"),
        ):
            err = sm.dll.AddToDataDefinition(
                sm.hSimConnect, def_id.value, datum, unit,
                SIMCONNECT_DATATYPE.SIMCONNECT_DATATYPE_FLOAT64,
                c_float(0), SIMCONNECT_UNUSED,
            )
            if not sm.IsHR(err, 0):
                print("[traffic] skip", datum.decode(), flush=True)
                continue
            fields.append(datum.decode())
        if "PLANE LATITUDE" not in fields or "PLANE LONGITUDE" not in fields:
            raise RuntimeError("traffic datum rejected")
        print("[traffic] fields " + ", ".join(fields), flush=True)
        req = sm.new_request_id()
        sm._treq = int(req.value)
        # SimConnect rejects a radius above 200 km. 80 NM stays inside that limit.
        radius = 80 * 1852
        print("[traffic] simulator aircraft stream on", flush=True)
        while not self._stop.is_set():
            with lock:
                found.clear()
                expect["n"] = 0
            err = sm.dll.RequestDataOnSimObjectType(
                sm.hSimConnect,
                req.value,
                def_id.value,
                radius,
                SIMCONNECT_SIMOBJECT_TYPE.SIMCONNECT_SIMOBJECT_TYPE_AIRCRAFT,
            )
            if not sm.IsHR(err, 0) and not getattr(self, "_req_warned", False):
                self._req_warned = True
                print("[traffic] request failed", int(err), flush=True)
            deadline = time.perf_counter() + 0.12
            while time.perf_counter() < deadline and not self._stop.is_set():
                with lock:
                    total = expect["n"]
                    got = len(found)
                if total and got >= total:
                    break
                time.sleep(0.02)
            with lock:
                rows = list(found)
            self._publish(rows, fields)
            self._stop.wait(0.05)

    def _publish(self, rows: list, fields: list[str]) -> None:
        own_lat = own_lon = None
        with _live_lock:
            data = _live_state.get("data") or {}
            if data.get("lat") is not None and data.get("lon") is not None:
                own_lat = float(data["lat"])
                own_lon = float(data["lon"])
        out = []
        for row in rows:
            if len(row) < 3:
                continue
            def col(name: str, default: float = 0.0) -> float:
                if name not in fields:
                    return default
                idx = fields.index(name)
                return row[idx] if idx < len(row) else default
            lat, lon, alt = col("PLANE LATITUDE"), col("PLANE LONGITUDE"), col("PLANE ALTITUDE")
            vs = col("VERTICAL SPEED")
            on_ground = col("SIM ON GROUND")
            agl = col("PLANE ALT ABOVE GROUND", 9999.0)
            # Parked and taxiing aircraft stay off the ND. Only airborne targets.
            if on_ground >= 0.5 or agl < 80.0:
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue
            if abs(lat) < 0.01 and abs(lon) < 0.01:
                continue
            if own_lat is not None:
                nm_n = (lat - own_lat) * 60.0
                nm_e = (lon - own_lon) * 60.0 * math.cos((own_lat + lat) * 0.5 * math.pi / 180.0)
                dist = (nm_n * nm_n + nm_e * nm_e) ** 0.5
                if dist < 0.08 or dist > 170.0:
                    continue
            else:
                dist = 0.0
            out.append((dist, {
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "alt": int(round(alt)),
                "vs": int(round(vs)),
            }))
        out.sort(key=lambda item: item[0])
        published = [item[1] for item in out[:40]]
        global _traffic_list
        with _traffic_lock:
            _traffic_list = published
        self._pub_n = getattr(self, "_pub_n", 0) + 1
        if self._pub_n % 4 == 1:
            print("[traffic] raw %d airborne %d" % (len(rows), len(published)), flush=True)


def _filter_fac(items, lat, lon, rng, limit):
    dlat = rng / 60.0
    dlon = rng / (60.0 * max(0.2, math.cos(math.radians(lat))))
    found = []
    for ident, ilat, ilon in items:
        if abs(ilat - lat) > dlat or abs(ilon - lon) > dlon:
            continue
        dist = haversine_nm(lat, lon, ilat, ilon)
        if dist > rng:
            continue
        found.append((dist, ident, ilat, ilon))
    found.sort()
    return [
        {"icao": ident, "lat": ilat, "lon": ilon, "dist": round(dist, 1)}
        for dist, ident, ilat, ilon in found[:limit]
    ]


def _fac_record_ok(raw: bytes, off: int) -> bool:
    if off + 25 > len(raw):
        return False
    ident = raw[off:off + 8].split(b"\x00", 1)[0].decode("ascii", "ignore").strip().upper()
    if not (2 <= len(ident) <= 6) or not ident.isalnum():
        return False
    lat, lon = struct.unpack_from("<dd", raw, off + 9)
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _parse_facility_packet(raw: bytes):
    """Packed facility record: 9-byte ident, then lat/lon. Stride depends on the kind."""
    if len(raw) < 32:
        return 0, []
    dw_size, _ver, dw_id, _req, count, _entry, _outof = struct.unpack_from("<7I", raw, 0)
    dw_size = min(int(dw_size), len(raw))
    count = int(count)
    if count <= 0:
        return int(dw_id), []
    header = 28
    stride = 0
    for guess in range(33, 96):
        if header + count * guess > dw_size + guess:
            continue
        if not _fac_record_ok(raw, header):
            continue
        if count == 1 or _fac_record_ok(raw, header + guess):
            stride = guess
            break
    if not stride:
        return int(dw_id), []
    items = []
    for i in range(count):
        off = header + i * stride
        if not _fac_record_ok(raw, off):
            continue
        ident = raw[off:off + 8].split(b"\x00", 1)[0].decode("ascii", "ignore").strip().upper()
        lat, lon = struct.unpack_from("<dd", raw, off + 9)
        items.append((ident, float(lat), float(lon)))
    return int(dw_id), items


class FacilityPoller(threading.Thread):
    """Airports, waypoints, VORs and NDBs from the simulator, filtered to the ND range."""

    _KINDS = {18: "airports", 19: "vors", 20: "ndbs", 21: "wpts"}

    def __init__(self):
        super().__init__(name="FacilityPoller", daemon=True)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self._serve()
            except Exception as exc:
                print("[nav] %s" % exc, flush=True)
                self._stop.wait(2.0)

    def _serve(self):
        import ctypes
        from ctypes import cast
        from SimConnect import SimConnect
        from SimConnect.Enum import SIMCONNECT_FACILITY_LIST_TYPE, SIMCONNECT_RECV_ID

        wanted = {
            int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_AIRPORT_LIST),
            int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_VOR_LIST),
            int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_NDB_LIST),
            int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_WAYPOINT_LIST),
        }
        chunks = []
        lock = threading.Lock()
        got_airports = False

        class _FacSim(SimConnect):
            def my_dispatch_proc(self, pData, cbData, pContext):
                try:
                    kind = int(pData.contents.dwID)
                    if kind in wanted:
                        raw = ctypes.string_at(pData, int(pData.contents.dwSize))
                        with lock:
                            chunks.append(raw)
                        return 0
                    return SimConnect.my_dispatch_proc(self, pData, cbData, pContext)
                except Exception:
                    return 0

        sm = _FacSim()
        print("[nav] simulator facility stream on", flush=True)
        types = (
            (SIMCONNECT_FACILITY_LIST_TYPE.SIMCONNECT_FACILITY_LIST_TYPE_AIRPORT, 18),
            (SIMCONNECT_FACILITY_LIST_TYPE.SIMCONNECT_FACILITY_LIST_TYPE_VOR, 19),
            (SIMCONNECT_FACILITY_LIST_TYPE.SIMCONNECT_FACILITY_LIST_TYPE_NDB, 20),
            (SIMCONNECT_FACILITY_LIST_TYPE.SIMCONNECT_FACILITY_LIST_TYPE_WAYPOINT, 21),
        )
        while not self._stop.is_set():
            ask = [item for item in types if item[1] != 18 or not got_airports]
            for item, _kind in ask:
                sm.dll.RequestFacilitiesList(sm.hSimConnect, item, sm.new_request_id().value)
            self._stop.wait(0.8)
            with lock:
                batch = list(chunks)
                chunks.clear()
            grouped = {"airports": [], "vors": [], "ndbs": [], "wpts": []}
            for raw in batch:
                kind, items = _parse_facility_packet(raw)
                name = self._KINDS.get(kind)
                if name and items:
                    grouped[name].extend(items)
            with _sim_fac_lock:
                if grouped["airports"]:
                    _sim_fac["airports"] = grouped["airports"]
                    got_airports = True
                for name in ("vors", "ndbs", "wpts"):
                    if grouped[name]:
                        _sim_fac[name] = grouped[name]
                snap = {k: list(v) for k, v in _sim_fac.items()}
            if any(grouped.values()):
                print(
                    "[nav] sim APT %d VOR %d NDB %d WPT %d" % (
                        len(snap["airports"]), len(snap["vors"]), len(snap["ndbs"]), len(snap["wpts"]),
                    ),
                    flush=True,
                )
            for _ in range(20):
                if self._stop.is_set():
                    break
                self._publish(snap)
                self._stop.wait(0.25)
        try:
            sm.exit()
        except Exception:
            pass

    def _publish(self, snap):
        global _nav_pack_live
        with _live_lock:
            data = _live_state.get("data") or {}
        try:
            lat = float(data.get("lat") or 0)
            lon = float(data.get("lon") or 0)
            rng = float(data.get("ndRange") or 40)
        except (TypeError, ValueError):
            return
        if abs(lat) < 0.2:
            return
        rng = max(10.0, min(320.0, rng))
        pack = {
            "live": 1,
            "airports": _filter_fac(snap["airports"], lat, lon, rng, 40),
            "vors": _filter_fac(snap["vors"], lat, lon, rng, 30),
            "ndbs": _filter_fac(snap["ndbs"], lat, lon, rng, 20),
            "wpts": _filter_fac(snap["wpts"], lat, lon, rng, 48),
        }
        with _nav_pack_lock:
            _nav_pack_live = pack


class WeatherPoller(threading.Thread):
    """Live cloud grid from the simulator. The ND draws it when WXR is on."""

    def __init__(self):
        super().__init__(name="WeatherPoller", daemon=True)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self._serve()
            except Exception as exc:
                print("[wxr] %s" % exc, flush=True)
                self._stop.wait(2.0)

    def _serve(self):
        import ctypes
        from SimConnect import SimConnect
        from SimConnect.Enum import SIMCONNECT_RECV_ID

        cloud_id = int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_CLOUD_STATE)
        hold = {"raw": None}
        lock = threading.Lock()

        class _WxSim(SimConnect):
            def my_dispatch_proc(self, pData, cbData, pContext):
                try:
                    if int(pData.contents.dwID) == cloud_id:
                        raw = ctypes.string_at(pData, int(pData.contents.dwSize))
                        with lock:
                            hold["raw"] = raw
                        return 0
                    return SimConnect.my_dispatch_proc(self, pData, cbData, pContext)
                except Exception:
                    return 0

        sm = _WxSim()
        print("[wxr] simulator cloud stream on", flush=True)
        spins = 0
        while not self._stop.is_set():
            with _live_lock:
                data = _live_state.get("data") or {}
            try:
                lat = float(data.get("lat") or 0)
                lon = float(data.get("lon") or 0)
                alt_ft = float(data.get("alt") or 0)
                rng = float(data.get("ndRange") or 40)
                tilt = float(data.get("wxrTilt") or 0)
            except (TypeError, ValueError):
                self._stop.wait(0.5)
                continue
            if abs(lat) < 0.2:
                self._stop.wait(0.5)
                continue
            rng = max(10.0, min(80.0, rng))
            dlat = rng / 60.0
            dlon = rng / (60.0 * max(0.2, math.cos(math.radians(lat))))
            alt_m = max(0.0, alt_ft * 0.3048 + tilt * 150.0)
            with lock:
                hold["raw"] = None
            sm.dll.WeatherRequestCloudState(
                sm.hSimConnect,
                sm.new_request_id().value,
                lat - dlat, lon - dlon, max(0.0, alt_m - 400.0),
                lat + dlat, lon + dlon, alt_m + 2500.0,
                0,
            )
            deadline = time.perf_counter() + 0.6
            raw = None
            while time.perf_counter() < deadline and not self._stop.is_set():
                with lock:
                    raw = hold["raw"]
                if raw:
                    break
                time.sleep(0.02)
            if raw and len(raw) >= 4096:
                grid = raw[-4096:]
                step = rng / 64.0
                cells = []
                for iy in range(64):
                    clat = (lat - dlat) + (iy + 0.5) * (2 * dlat) / 64.0
                    row = iy * 64
                    for ix in range(64):
                        level = grid[row + ix]
                        if level < 48:
                            continue
                        clon = (lon - dlon) + (ix + 0.5) * (2 * dlon) / 64.0
                        intensity = level / 255.0
                        cells.append((level, {
                            "lat": round(clat, 4),
                            "lon": round(clon, 4),
                            "r_nm": round(step * 0.9, 2),
                            "intensity": round(intensity, 2),
                            "turb": level >= 220,
                        }))
                cells.sort(key=lambda item: item[0], reverse=True)
                published = [item[1] for item in cells[:420]]
                with _wxr_lock:
                    global _wxr_cells
                    _wxr_cells = published
                spins += 1
                if spins % 4 == 1:
                    print("[wxr] live cells %d" % len(published), flush=True)
            self._stop.wait(0.45)
        try:
            sm.exit()
        except Exception:
            pass


class NetworkPoller(threading.Thread):
    """Live VATSIM or IVAO pilots near the aircraft. Off leaves the sim list alone."""

    def __init__(self):
        super().__init__(daemon=True, name="network-traffic")
        self._stop = threading.Event()
        self._kick = threading.Event()

    def stop(self):
        self._stop.set()
        self._kick.set()

    def kick(self):
        self._kick.set()

    def run(self):
        global _net_pilots, _net_error, _net_source
        while not self._stop.is_set():
            with _net_lock:
                mode = _net_mode
            if mode not in ("vatsim", "ivao"):
                self._kick.wait(1.0)
                self._kick.clear()
                continue
            with _own_lock:
                olat, olon = _own_ll
            if abs(olat) < 0.2:
                self._kick.wait(1.0)
                self._kick.clear()
                continue
            try:
                pilots = _fetch_vatsim(olat, olon) if mode == "vatsim" else _fetch_ivao(olat, olon)
                with _net_lock:
                    if _net_mode == mode:
                        _net_pilots = pilots
                        _net_error = ""
                        _net_source = mode
                print("[net] %s %d" % (mode, len(pilots)))
            except Exception as exc:
                with _net_lock:
                    _net_error = "VATSIM-Liste nicht erreichbar." if mode == "vatsim" else "IVAO-Liste nicht erreichbar."
                print("[net] %s %s" % (mode, type(exc).__name__))
            self._kick.wait(15.0)
            self._kick.clear()


def _http_json(url: str):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "FenixDisplay/0.2", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _near_box(lat, lon, olat, olon) -> bool:
    return abs(lat - olat) <= 1.6 and abs(lon - olon) <= 2.4


def _fetch_vatsim(olat: float, olon: float) -> list:
    payload = _http_json("https://data.vatsim.net/v3/vatsim-data.json")
    out = []
    for pilot in payload.get("pilots") or []:
        try:
            lat = float(pilot.get("latitude"))
            lon = float(pilot.get("longitude"))
            alt = float(pilot.get("altitude") or 0)
            gs = float(pilot.get("groundspeed") or 0)
        except (TypeError, ValueError):
            continue
        if abs(lat) < 0.2 or not _near_box(lat, lon, olat, olon) or gs < 40:
            continue
        out.append({
            "lat": lat, "lon": lon, "alt": alt, "vs": 0.0,
            "cs": str(pilot.get("callsign") or "")[:8],
            "ground": False,
        })
    out.sort(key=lambda item: haversine_nm(olat, olon, item["lat"], item["lon"]))
    return out[:80]


def _fetch_ivao(olat: float, olon: float) -> list:
    payload = _http_json("https://api.ivao.aero/v2/tracker/whazzup")
    pilots = []
    if isinstance(payload, dict):
        clients = payload.get("clients")
        if isinstance(clients, dict) and isinstance(clients.get("pilots"), list):
            pilots = clients["pilots"]
        elif isinstance(payload.get("pilots"), list):
            pilots = payload["pilots"]
    elif isinstance(payload, list):
        pilots = payload
    out = []
    for pilot in pilots:
        if not isinstance(pilot, dict):
            continue
        track = pilot.get("lastTrack") if isinstance(pilot.get("lastTrack"), dict) else pilot
        try:
            lat = float(track.get("latitude") if track.get("latitude") is not None else track.get("lat"))
            lon = float(track.get("longitude") if track.get("longitude") is not None else track.get("lon"))
            alt = float(track.get("altitude") or track.get("alt") or 0)
            gs = float(track.get("groundSpeed") or track.get("groundspeed") or 0)
            vs = float(track.get("verticalSpeed") or track.get("vs") or 0)
        except (TypeError, ValueError):
            continue
        if abs(lat) < 0.2 or not _near_box(lat, lon, olat, olon):
            continue
        on_ground = track.get("onGround")
        if on_ground is None:
            on_ground = track.get("on_ground")
        if on_ground is True or (on_ground is None and gs < 40):
            continue
        out.append({
            "lat": lat, "lon": lon, "alt": alt, "vs": vs,
            "cs": str(pilot.get("callsign") or "")[:8],
            "ground": False,
        })
    out.sort(key=lambda item: haversine_nm(olat, olon, item["lat"], item["lon"]))
    return out[:80]


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    global _STREAMER
    _repair_stdio()
    # The port has to answer before SimConnect and the nav database.
    # Displays open with the Main and must not land on a missing page.
    try:
        httpd = PreviewHTTPServer((BIND_HOST, PORT), Handler)
    except OSError as exc:
        print("Port %s ist schon belegt (%s)." % (PORT, exc))
        return
    threading.Thread(target=httpd.serve_forever, name="preview-http", daemon=True).start()
    if not AIRAC_DB.exists():
        print("AIRAC DB missing — running setup_airac.py ...")
        import setup_airac
        setup_airac.build_db()

    streamer = SimConnectStreamer()
    _STREAMER = streamer
    streamer.start()
    traffic = TrafficPoller()
    traffic.start()
    facilities = FacilityPoller()
    facilities.start()
    weather = WeatherPoller()
    weather.start()
    global _NET_POLLER
    _net_load()
    network = NetworkPoller()
    _NET_POLLER = network
    network.start()
    global _DCDU_POLLER
    _dcdu_load()
    dcdu_link = DcduPoller()
    _DCDU_POLLER = dcdu_link
    dcdu_link.start()
    clients = ClientWatch()
    clients.start()
    fp_poller = FenixFlightPlanPoller()
    fp_poller.start()
    lan_ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        lan_ip = ""
    print(f"MyOwnA320 preview server http://{BIND_HOST}:{PORT}/  (cwd={TOOLS})")
    _lan = _lan_ipv4() or ([lan_ip] if lan_ip else [])
    print("Local: http://127.0.0.1:%s/  Andere PCs: %s" % (
        PORT,
        ", ".join(f"http://{ip}:{PORT}/" for ip in _lan) or "(keine LAN-Adresse)",
    ))
    print(f"AIRAC: {AIRAC_DB} exists={AIRAC_DB.exists()}")
    print("SimConnect live: /ws/live + /api/live/status (auto-reconnect)")
    print("Fenix FP: GraphQL :8083 aircraft.fms.route -> ND magenta")
    try:
        import runway_live
        runway_live.start_load(TOOLS / "server" / "runways.json")
    except Exception as exc:
        print("runways.json:", exc, flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        httpd.shutdown()
    finally:
        fp_poller.stop()
        traffic.stop()
        facilities.stop()
        weather.stop()
        network.stop()
        dcdu_link.stop()
        clients.stop()
        streamer.stop()


if __name__ == "__main__":
    main()

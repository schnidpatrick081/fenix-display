"""Panel.

Erkennt angeschlossene Panels an den COM-Ports und startet sie.
Der Display-Launcher wird hier nicht angefasst.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from tkinter import BOTH, Frame, Label, Tk, ttk

BAUD = 115200
LIVE = "http://127.0.0.1:8765"
_BG = "#0e1418"
_CARD = "#182128"
_TEXT = "#e8eef2"
_MUTED = "#8ea0ab"
_ACCENT = "#6fbfb0"
_AMBER = "#f0c36a"
_WARN = "#d2a04a"
_OFF = "#5c6b74"
_LIVE = "#7dcea0"

# IN1: bit0 XFER, 1 VHF1, 2 VHF2, 3 VHF3, 4 HF1, 5 SEL, 6 AM, 7 HF2
# IN2: bit0 NAV, 1 VOR, 2 ILS, 3 MLS, 4 ADF, 5 ON/OFF (Host invertiert)
_IN1 = ("XFER", "VHF1", "VHF2", "VHF3", "HF1", "SEL", "AM", "HF2")
_IN2 = ("NAV", "VOR", "ILS", "MLS", "ADF", "ON", "", "")
# LED2 bit, LED1 bit, or LED3 name. Output-Nummern aus der RMP-Firmware.
_LAMP = {
    "VHF1": (2, 0),
    "VHF2": (2, 1),
    "VHF3": (2, 2),
    "HF1": (2, 3),
    "AM": (2, 4),
    "HF2": (2, 5),
    "NAV": (2, 6),
    "VOR": (2, 7),
    "ADF": (1, 6),
}


def _bits(text: str) -> int:
    value = 0
    for ch in text:
        value = (value << 1) | (1 if ch == "1" else 0)
    return value & 0xFF


def _clamp_mhz(mhz: float) -> float:
    if mhz < 118.0:
        return 118.0
    if mhz > 136.990:
        return 136.990
    return mhz


def _tune_khz_int(text: str, thousandths: int) -> str:
    try:
        khz = int(round(float(text) * 1000))
    except (TypeError, ValueError):
        return text
    nxt = khz + thousandths
    if nxt < 118000 or nxt > 136990:
        return text
    return f"{nxt / 1000.0:07.3f}"


def _tune_mhz(text: str, whole: int) -> str:
    return _tune_khz_int(text, whole * 1000)


def _tune_khz(text: str, direction: int) -> str:
    return _tune_khz_int(text, 5 * direction)


def _fmt_mhz(value) -> str:
    try:
        mhz = float(value)
    except (TypeError, ValueError):
        return "------"
    if mhz > 1000:
        mhz = mhz / 1000.0
    if mhz < 100 or mhz > 150:
        return "------"
    return f"{mhz:07.3f}"


# Feste Plätze. Ein angestecktes USB-Panel füllt seinen Platz, der Rest bleibt offline.
_TABS = (("fo", "First Officer"), ("cpt", "Captain"), ("oh", "Overhead"))


def _place(ident: str) -> tuple[str, str, str]:
    """Reiter, Platz, Anzeigename. FO rechts, Captain links, Overhead oben."""
    name, fields = _ident_fields(ident)
    upper = ident.upper()
    family = (name or "Panel").split(",")[0].strip()
    fu = family.upper()
    seat = fields.get("SEAT", "").upper()
    if seat not in ("FO", "CPT"):
        if "SEAT:FO" in upper:
            seat = "FO"
        elif "SEAT:CPT" in upper:
            seat = "CPT"
    if any(k in upper for k in ("OVERHEAD", "OHP", "HYD-FUEL", "HYD FUEL", "HYDFUEL")) or fu.startswith("OH"):
        if "HYD" in upper:
            return "oh", "hyd", "Hyd Fuel"
        return "oh", family.lower().replace(" ", "-"), family
    fo = seat == "FO" or fu.endswith(" FO") or "ACP 2" in fu or "ACP2" in fu
    cpt = seat == "CPT" or " CPT" in f" {fu}" or "ACP 1" in fu or "ACP1" in fu or "DOOR" in fu
    if fo and "RMP" in fu:
        return "fo", "rmp", "RMP"
    if fo and "ACP" in fu:
        return "fo", "acp", "ACP"
    if fo:
        return "fo", family.lower().replace(" ", "-"), family
    if "RMP" in fu and (cpt or seat != "FO"):
        return "cpt", "rmp", "RMP"
    if cpt and "ACP" in fu:
        return "cpt", "acp", "ACP"
    if "DOOR" in fu:
        return "cpt", "door", "Door"
    if cpt:
        return "cpt", family.lower().replace(" ", "-"), family
    return "cpt", family.lower().replace(" ", "-"), family


def _ident_fields(ident: str) -> tuple[str, dict[str, str]]:
    head = ident.split(";", 1)[0]
    name = head.replace("IDENT:", "", 1).split(",")[0].strip()
    fields: dict[str, str] = {}
    for part in ident.split(";"):
        if ":" not in part:
            continue
        key, value = part.split(":", 1)
        fields[key.strip().upper()] = value.strip()
    return name, fields


def _busy(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    for attr in ("errno", "winerror"):
        if getattr(exc, attr, None) in (5, 13, 32):
            return True
    text = str(exc).upper()
    return "ZUGRIFF" in text or "ACCESS" in text or "DENIED" in text or "PERMISSION" in text


def _com_ports() -> list[str]:
    from serial.tools import list_ports

    found = []
    for port in list_ports.comports():
        hwid = (port.hwid or "").upper()
        if "ACPI" in hwid:
            continue
        found.append(port.device)
    return found


def _open_quiet(port: str):
    import serial

    return serial.Serial(port, BAUD, timeout=0.15, write_timeout=0.4)


def _close_quiet(ser) -> None:
    try:
        ser.dtr = False
        ser.rts = False
        time.sleep(0.05)
        ser.close()
    except Exception:
        pass


class Panel:
    def __init__(self, port: str) -> None:
        self.port = port
        self.ser = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.ident = ""
        self.seat = ""
        self.rmp = 1
        self.is_rmp = False
        self.in1 = 0
        self.in2 = 0
        self.have = False
        self.synced = False
        self.last_out = ""
        self.last_act = ""
        self.last_beat = 0.0
        self.tx = ""
        self.lit = ""
        self.switch_on = False
        self.switch_raw = False
        self.switch_at = 0.0
        self.last_knob = 0.0
        self.glass_lock = threading.Lock()
        self.last_lamps = ""
        self.show_act = ""
        self.show_stby = ""
        self.glass_act = ""
        self.glass_stby = ""
        self.dsp1_at = 0.0
        self.dsp2_at = 0.0
        self.bright_at = 0.0
        self.seen_stby = ""
        self.seen_at = 0.0
        self.dirty = False
        self.dial_lock = False
        self.hold_until = 0.0
        self.mhz_pend = 0
        self.khz_pend = 0
        self.step_at = 0.0
        self.step_stby = ""
        self.status = "suche"
        self.alive = False


class PanelMain:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.scan_lock = threading.Lock()
        self.ui_lock = threading.Lock()
        self.panels: dict[str, Panel] = {}
        self.notes: dict[str, str] = {}
        self.live: dict = {}
        self.live_ok = False
        self.txq: queue.Queue = queue.Queue()
        threading.Thread(target=self._tx_loop, name="panel-tx", daemon=True).start()
        self.opening: set[str] = set()
        self.retry_at: dict[str, float] = {}

        self._cards: dict[str, dict] = {}
        self.sticky: dict[str, dict] = {}
        self.root = Tk()
        self.root.title("Panel")
        self.root.geometry("580x460+80+80")
        self.root.minsize(460, 320)
        self.root.configure(bg=_BG)
        self._build_window()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(50, self._paint)
        threading.Thread(target=self._live_loop, name="panel-live", daemon=True).start()
        threading.Thread(target=self._watch, name="panel-watch", daemon=True).start()

    def _build_window(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background=_BG, borderwidth=0, tabmargins=(4, 6, 0, 0))
        style.configure(
            "TNotebook.Tab",
            background="#1a2228",
            foreground=_MUTED,
            padding=(18, 8),
            font=("Segoe UI", 11),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", _CARD)],
            foreground=[("selected", _TEXT)],
        )
        style.configure(
            "Go.TButton",
            background="#243038",
            foreground=_TEXT,
            borderwidth=0,
            focusthickness=0,
            focuscolor=_BG,
            font=("Segoe UI", 11),
            padding=(16, 8),
        )
        style.map(
            "Go.TButton",
            background=[("active", "#2e3c44"), ("disabled", "#1a2228")],
            foreground=[("disabled", _OFF)],
        )
        head = Frame(self.root, bg=_BG)
        head.pack(fill="x", padx=22, pady=(18, 4))
        Label(head, text="Panel", bg=_BG, fg=_TEXT, font=("Segoe UI", 22, "bold"), anchor="w").pack(side="left")
        self.link = Label(head, text="Fenix aus", bg=_BG, fg=_OFF, font=("Segoe UI", 10), anchor="e")
        self.link.pack(side="right", pady=(10, 0))
        self.note = Label(self.root, text="", bg=_BG, fg=_WARN, font=("Segoe UI", 10), anchor="w")
        self.note.pack(fill="x", padx=24)

        self.pages: dict[str, Frame] = {}
        self.book = ttk.Notebook(self.root)
        self.book.pack(fill=BOTH, expand=True, padx=22, pady=(12, 8))
        for key, label in _TABS:
            page = Frame(self.book, bg=_BG)
            self.book.add(page, text=f"  {label}  ")
            self.pages[key] = page
            inner = Frame(page, bg=_BG)
            inner.pack(fill=BOTH, expand=True, padx=12, pady=12)
            self.pages[key] = inner
        foot = Frame(self.root, bg=_BG)
        foot.pack(fill="x", padx=22, pady=(0, 18))
        self.start_btn = ttk.Button(foot, text="Panels starten", style="Go.TButton", command=self.start_clicked)
        self.start_btn.pack(side="left")

    def _card(self, key: str, tab: str) -> dict:
        found = self._cards.get(key)
        if found is not None:
            return found
        outer = Frame(self.pages[tab], bg=_BG)
        outer.pack(fill="x", pady=(0, 10))
        bar = Frame(outer, bg=_OFF, width=4, height=72)
        bar.pack(side="left", fill="y")
        bar.pack_propagate(False)
        box = Frame(outer, bg=_CARD, padx=14, pady=12)
        box.pack(side="left", fill="x", expand=True)
        top = Frame(box, bg=_CARD)
        top.pack(fill="x")
        title = Label(top, text="", bg=_CARD, fg=_TEXT, font=("Segoe UI", 13, "bold"), anchor="w")
        title.pack(side="left")
        state = Label(top, text="offline", bg=_CARD, fg=_OFF, font=("Segoe UI", 11, "bold"), anchor="e")
        state.pack(side="right")
        port = Label(top, text="", bg=_CARD, fg=_MUTED, font=("Segoe UI", 10), anchor="e")
        port.pack(side="right", padx=(0, 12))
        tx = Label(box, text="", bg=_CARD, fg=_AMBER, font=("Consolas", 16), anchor="w")
        tx.pack(fill="x", pady=(8, 0))
        found = {"outer": outer, "bar": bar, "title": title, "port": port, "state": state, "tx": tx, "tab": tab}
        self._cards[key] = found
        return found

    def close(self) -> None:
        self.stop.set()
        with self.ui_lock:
            panels = list(self.panels.values())
        for panel in panels:
            panel.stop.set()
            with panel.lock:
                if panel.ser is not None:
                    _close_quiet(panel.ser)
                    panel.ser = None
        self.root.destroy()

    def start_clicked(self) -> None:
        self.retry_at.clear()

    def _watch(self) -> None:
        known: set[str] = set()
        while not self.stop.is_set():
            ports = set(_com_ports())
            if ports != known:
                print(f"[panel] ports {sorted(ports)}", flush=True)
                known = set(ports)
            for port in list(self.panels):
                if port not in ports:
                    self._drop_port(port)
            for port in ports:
                with self.ui_lock:
                    alive = port in self.panels and self.panels[port].alive
                    opening = port in self.opening
                    wait = self.retry_at.get(port, 0.0)
                if alive or opening or time.monotonic() < wait:
                    continue
                self.opening.add(port)
                threading.Thread(target=self._open_job, args=(port,), name=f"open-{port}", daemon=True).start()
            self.stop.wait(0.1)

    def _open_job(self, port: str) -> None:
        try:
            self._start_port(port)
        finally:
            self.opening.discard(port)

    def _drop_port(self, port: str) -> None:
        with self.ui_lock:
            panel = self.panels.pop(port, None)
            self.notes.pop(port, None)
        self.retry_at.pop(port, None)
        if panel is None:
            return
        panel.alive = False
        panel.stop.set()
        with panel.lock:
            if panel.ser is not None:
                _close_quiet(panel.ser)
                panel.ser = None
        print(f"[panel] {port} offline", flush=True)
        self._keep(panel, clear_port=True)
        self._kick()

    def _start_port(self, port: str) -> None:
        try:
            ser = _open_quiet(port)
        except Exception as exc:
            self.retry_at[port] = time.monotonic() + 1.5
            if _busy(exc):
                with self.ui_lock:
                    self.notes[port] = "Zugriff verweigert"
                print(f"[panel] {port} belegt", flush=True)
            else:
                with self.ui_lock:
                    self.notes[port] = "nicht erreichbar"
                print(f"[panel] {port} {exc}", flush=True)
            self._kick()
            return
        ident = self._read_ident(ser)
        if not ident:
            _close_quiet(ser)
            with self.ui_lock:
                self.notes.pop(port, None)
            self.retry_at[port] = time.monotonic() + 1.2
            print(f"[panel] {port} kein Panel", flush=True)
            return
        tab, _slot, _title = _place(ident)
        panel = Panel(port)
        panel.ser = ser
        panel.ident = ident
        panel.alive = True
        upper = ident.upper()
        panel.is_rmp = "RMP" in upper and _slot == "rmp"
        panel.seat = "FO" if tab == "fo" else "CPT"
        panel.rmp = 2 if tab == "fo" else 1
        panel.status = "live"
        with self.ui_lock:
            old = self.panels.get(port)
            self.notes.pop(port, None)
            self.panels[port] = panel
        if old is not None:
            old.stop.set()
        print(f"[panel] {port} {ident}", flush=True)
        threading.Thread(target=self._read_loop, args=(panel,), name=f"panel-{port}", daemon=True).start()
        with panel.lock:
            try:
                if panel.ser is not None:
                    panel.ser.write(b"REQ\nCFG:ROT0000;\n")
                    panel.ser.flush()
            except Exception:
                pass
        self._kick()

    def _read_ident(self, ser) -> str:
        deadline = time.monotonic() + 2.4
        buf = b""
        next_ask = time.monotonic()
        while time.monotonic() < deadline and not self.stop.is_set():
            now = time.monotonic()
            if now >= next_ask:
                try:
                    ser.write(b"IDENT\n")
                    ser.flush()
                except Exception:
                    return ""
                next_ask = now + 0.35
            try:
                chunk = ser.read(256)
            except Exception:
                return ""
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").strip()
                if line.upper().startswith("IDENT:"):
                    return line
        return ""

    def _read_loop(self, panel: Panel) -> None:
        buf = b""
        while not panel.stop.is_set() and not self.stop.is_set():
            with panel.lock:
                ser = panel.ser
            if ser is None:
                break
            try:
                chunk = ser.read(256)
            except Exception as exc:
                panel.status = "getrennt"
                panel.alive = False
                print(f"[panel] {panel.port} {exc}", flush=True)
                break
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    try:
                        self._on_line(panel, raw.decode("utf-8", "replace").strip())
                    except Exception as exc:
                        print(f"[panel] {panel.port} zeile {exc}", flush=True)
            if panel.have and panel.is_rmp:
                self._send_glass(panel)
        panel.alive = False
        with panel.lock:
            if panel.ser is not None:
                _close_quiet(panel.ser)
                panel.ser = None
        with self.ui_lock:
            if self.panels.get(panel.port) is panel:
                del self.panels[panel.port]
        self.retry_at[panel.port] = time.monotonic() + 0.4
        self._keep(panel, clear_port=True)
        self._kick()

    def _on_line(self, panel: Panel, line: str) -> None:
        upper = line.upper()
        if upper.startswith("IDENT:"):
            panel.ident = line
            return
        if not panel.is_rmp or "IN1:" not in upper or "IN2:" not in upper:
            return
        in1 = in2 = None
        rt1 = rt2 = 0
        for part in upper.split(";"):
            if part.startswith("IN1:") and len(part) >= 12:
                in1 = _bits(part[4:12])
            elif part.startswith("IN2:") and len(part) >= 12:
                in2 = _bits(part[4:12])
            elif part.startswith("RT1:"):
                try:
                    rt1 = int(part[4:])
                except ValueError:
                    rt1 = 0
            elif part.startswith("RT2:"):
                try:
                    rt2 = int(part[4:])
                except ValueError:
                    rt2 = 0
        if in1 is None or in2 is None:
            return
        first = not panel.have
        prev1, prev2 = panel.in1, panel.in2
        panel.in1, panel.in2 = in1, in2
        panel.have = True
        now = time.monotonic()
        if rt1 or rt2:
            panel.last_knob = now
            print(f"[panel] {panel.port} dreh innen {rt1:+d} aussen {rt2:+d}", flush=True)
        elif in1 != prev1 or in2 != prev2:
            print(f"[panel] {panel.port} in {in1:08b} {in2:08b}", flush=True)
        bit_on = bool(in2 & 0x20)
        if not bit_on and (rt1 or rt2 or now - panel.last_knob < 0.5):
            bit_on = True
        if bit_on != panel.switch_raw:
            panel.switch_raw = bit_on
            panel.switch_at = now
        if first or (bit_on and not panel.switch_on):
            panel.switch_on = bit_on
            self._send(panel, "power", "", 1 if panel.switch_on else 0)
            panel.last_act = "ON" if panel.switch_on else "OFF"
            panel.last_out = ""
            self._push(panel)
            if first:
                return
        for bit, name in enumerate(_IN1):
            if (in1 & (1 << bit)) and not (prev1 & (1 << bit)):
                if name != "XFER":
                    panel.lit = name
                self._send(panel, "xfer" if name == "XFER" else "mode", "" if name == "XFER" else name)
                panel.last_act = name
                panel.last_out = ""
        for bit, name in enumerate(_IN2):
            if not name or bit == 5:
                continue
            if (in2 & (1 << bit)) and not (prev2 & (1 << bit)):
                panel.lit = name
                self._send(panel, "mode", name)
                panel.last_act = name
                panel.last_out = ""
        if rt2:
            self._nudge(panel, "mhz+" if rt2 > 0 else "mhz-", rt2)
        if rt1:
            self._nudge(panel, "khz+" if rt1 > 0 else "khz-", rt1)

    def _nudge(self, panel: Panel, act: str, delta: int) -> None:
        count = min(4, abs(delta))
        panel.switch_on = True
        for _ in range(count):
            self.txq.put((panel, act, panel.lit, None))
        panel.last_act = act

    def _paint_digits(self, panel: Panel) -> None:
        parts: list[str] = []
        shown: list[str] = []
        if len(panel.show_act) == 7 and panel.show_act[3] == "." and panel.show_act != panel.glass_act:
            parts.append(f"DSP1:{panel.show_act};\n")
            shown.append(panel.show_act)
        if len(panel.show_stby) == 7 and panel.show_stby[3] == "." and panel.show_stby != panel.glass_stby:
            parts.append(f"DSP2:{panel.show_stby};\n")
            shown.append(panel.show_stby)
        if not parts:
            panel.dirty = False
            return
        parts = ["DISP_BL:15;\n", *parts]
        if not self._write_parts(panel, parts, "".join(parts), [panel.show_act, panel.show_stby], block=True):
            panel.dirty = True
            return
        if any(p.startswith("DSP1") for p in parts):
            panel.glass_act = panel.show_act
        if any(p.startswith("DSP2") for p in parts):
            panel.glass_stby = panel.show_stby
        panel.dirty = False

    def _paint_freq(self, panel: Panel) -> None:
        parts = ["STATE:01;\n"]
        shown = []
        if len(panel.show_act) == 7 and panel.show_act[3] == ".":
            parts.append(f"DSP1:{panel.show_act};\n")
            shown.append(panel.show_act)
        if len(panel.show_stby) == 7 and panel.show_stby[3] == ".":
            parts.append(f"DSP2:{panel.show_stby};\n")
            shown.append(panel.show_stby)
        if len(shown) < 2:
            return
        self._write_parts(panel, parts, "".join(parts), shown, block=True)

    def _tx_loop(self) -> None:
        while not self.stop.is_set():
            try:
                panel, act, mode, value = self.txq.get(timeout=0.2)
            except queue.Empty:
                continue
            self._send(panel, act, mode, value)

    def _send(self, panel: Panel, act: str, mode: str, value=None) -> None:
        body = {"rmp": panel.rmp, "act": act, "mode": mode or panel.lit}
        if value is not None:
            body["value"] = value
        raw = json.dumps(body).encode()
        req = urllib.request.Request(
            LIVE + "/api/live/rmp",
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=0.4) as resp:
                resp.read()
            print(f"[panel] {panel.port} {act} {mode} rmp{panel.rmp}", flush=True)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[panel] send {act} {exc}", flush=True)

    def _live_loop(self) -> None:
        while not self.stop.is_set():
            try:
                self._ws_loop()
            except Exception as exc:
                print(f"[panel] live {exc}", flush=True)
                self._poll()
                with self.ui_lock:
                    panels = [p for p in self.panels.values() if p.alive and p.is_rmp]
                for panel in panels:
                    self._push(panel)
                time.sleep(0.2)

    def _ws_loop(self) -> None:
        sock = socket.create_connection(("127.0.0.1", 8765), timeout=2)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                "GET /ws/live?du=rmp HTTP/1.1\r\n"
                "Host: 127.0.0.1:8765\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("websocket zu")
            buf += chunk
        buf = buf.split(b"\r\n\r\n", 1)[1]
        sock.settimeout(None)
        print("[panel] live strom", flush=True)
        while not self.stop.is_set():
            payload, buf = self._ws_frame(sock, buf)
            if payload is None:
                raise OSError("websocket zu")
            if not payload:
                continue
            try:
                msg = json.loads(payload)
            except json.JSONDecodeError:
                continue
            data = msg.get("data") if isinstance(msg, dict) else None
            if not isinstance(data, dict):
                continue
            with self.ui_lock:
                self.live.update(data)
                self.live_ok = bool(msg.get("connected", True))
            with self.ui_lock:
                panels = [p for p in self.panels.values() if p.alive and p.is_rmp]
            for panel in panels:
                self._push(panel)

    def _ws_frame(self, sock: socket.socket, buf: bytes) -> tuple[bytes | None, bytes]:
        while True:
            while len(buf) < 2:
                chunk = sock.recv(65536)
                if not chunk:
                    return None, buf
                buf += chunk
            ln = buf[1] & 0x7F
            i = 2
            if ln == 126:
                while len(buf) < 4:
                    buf += sock.recv(65536)
                ln = struct.unpack("!H", buf[2:4])[0]
                i = 4
            elif ln == 127:
                while len(buf) < 10:
                    buf += sock.recv(65536)
                ln = struct.unpack("!Q", buf[2:10])[0]
                i = 10
            while len(buf) < i + ln:
                chunk = sock.recv(65536)
                if not chunk:
                    return None, buf
                buf += chunk
            header = buf[0]
            payload = buf[i:i + ln]
            buf = buf[i + ln:]
            opcode = header & 0x0F
            if opcode == 0x8:
                return None, buf
            if opcode == 0x1:
                return payload, buf
            return b"", buf

    def _poll(self) -> None:
        try:
            with urllib.request.urlopen(LIVE + "/api/live/state?aircraft=fenix", timeout=0.5) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            with self.ui_lock:
                self.live = payload.get("data") or {}
                self.live_ok = bool(payload.get("connected"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            with self.ui_lock:
                self.live_ok = False

    def _freqs(self, data: dict, panel: Panel) -> tuple[str, str, str]:
        mode = panel.lit or str(data.get(f"rmp{panel.rmp}Mode") or ("VHF2" if panel.rmp == 2 else "VHF1"))
        active = data.get(f"rmp{panel.rmp}Active")
        stby = data.get(f"rmp{panel.rmp}Stby")
        key = {"VHF1": "vhf1", "VHF2": "vhf2", "VHF3": "vhf3"}.get(mode)
        if active is None and key:
            active = data.get(f"{key}Active")
        if stby is None and key:
            stby = data.get(f"{key}Stby")
        return _fmt_mhz(active), _fmt_mhz(stby), mode

    def _push(self, panel: Panel) -> None:
        if not panel.have:
            return
        with self.ui_lock:
            data = dict(self.live)
        active, stby, mode = self._freqs(data, panel)
        now = time.monotonic()
        if active != "------":
            panel.show_act = active
        if panel.switch_on and not panel.switch_raw and now - panel.switch_at >= 1.0 and now - panel.last_knob >= 0.5:
            panel.switch_on = False
            self._send(panel, "power", "", 0)
            panel.last_act = "OFF"
        led1 = led2 = 0
        ils = mls = False
        lamp = _LAMP.get(mode)
        if lamp:
            if lamp[0] == 1:
                led1 = 1 << lamp[1]
            else:
                led2 = 1 << lamp[1]
        elif mode == "ILS":
            ils = True
        elif mode == "MLS":
            mls = True
        parts = [
            "STATE:01;\n",
            "DISP_BL:15;\n",
            "BL:255;\n",
            f"LED1:{led1:08b};\n",
            f"LED2:{led2:08b};\n",
            f"LED3:{'1' if mls else '0'}{'1' if ils else '0'};\n",
        ]
        panel.lamp_parts = parts
        if stby != "------":
            panel.show_stby = stby

    def _send_glass(self, panel: Panel) -> None:
        now = time.monotonic()
        act = panel.show_act
        stby = panel.show_stby
        line = ""
        kind = ""
        stby_changed = len(stby) == 7 and stby[3] == "." and stby != panel.glass_stby
        act_changed = len(act) == 7 and act[3] == "." and act != panel.glass_act
        if stby_changed or self._dsp_due(stby, panel.glass_stby, panel.dsp2_at, now):
            line = f"DSP2:{stby};\n"
            kind = "d2"
        elif act_changed or self._dsp_due(act, panel.glass_act, panel.dsp1_at, now):
            line = f"DSP1:{act};\n"
            kind = "d1"
        elif now - panel.bright_at >= 1.5:
            line = "DISP_BL:15;\n"
            kind = "bl"
        elif now - panel.last_beat >= 1.5:
            line = "STATE:01;\n"
            kind = "st"
        if not line:
            return
        shown = [act, stby] if kind in ("d1", "d2") else []
        if not self._write_parts(panel, [line], line, shown, remember=False):
            return
        if kind in ("d1", "d2"):
            text = "  ".join(s for s in shown if s)
            if text and text != panel.tx:
                panel.tx = text
                print(f"[panel] {panel.port} -> {panel.tx}", flush=True)
        if kind == "d2":
            panel.glass_stby = stby
            panel.dsp2_at = now
        elif kind == "d1":
            panel.glass_act = act
            panel.dsp1_at = now
        elif kind == "bl":
            panel.bright_at = now
        else:
            panel.last_beat = now

    def _dsp_due(self, text: str, sent: str, sent_at: float, now: float) -> bool:
        if len(text) != 7 or text[3] != ".":
            return False
        if text != sent:
            return True
        return now - sent_at >= 0.45

    def _write_parts(self, panel: Panel, parts: list[str], out: str, shown: list[str], block: bool = False, remember: bool = True) -> bool:
        if remember and out == panel.last_out:
            return True
        if block:
            locked = panel.glass_lock.acquire(timeout=0.04)
        else:
            locked = panel.glass_lock.acquire(blocking=False)
        if not locked:
            return False
        try:
            for part in parts:
                raw = part.encode("ascii")
                with panel.lock:
                    ser = panel.ser
                    if ser is None:
                        return False
                    try:
                        ser.write(raw)
                    except Exception:
                        return False
            if remember:
                panel.last_out = out
                if any(part.startswith("DSP") for part in parts):
                    text = "  ".join(s for s in shown if s)
                    if text != panel.tx:
                        panel.tx = text
                        print(f"[panel] {panel.port} -> {panel.tx or 'AUS'}", flush=True)
            return True
        finally:
            panel.glass_lock.release()

    def _kick(self) -> None:
        if self.stop.is_set():
            return
        try:
            self.root.after(0, self._paint_once)
        except Exception:
            pass

    def _paint(self) -> None:
        if self.stop.is_set():
            return
        self._paint_once()
        self.root.after(100, self._paint)

    def _paint_once(self) -> None:
        if self.stop.is_set():
            return
        with self.ui_lock:
            panels = [p for p in self.panels.values() if p.alive]
            notes = dict(self.notes)
            live = self.live_ok
        self.link.configure(text="Fenix live" if live else "Fenix aus", fg=_LIVE if live else _OFF)
        self.note.configure(text="   ".join(f"{port}  {text}" for port, text in notes.items()))
        for panel in panels:
            if panel.ident:
                self._keep(panel, clear_port=not panel.alive)
        with self.ui_lock:
            sticky = {key: dict(view) for key, view in self.sticky.items()}
        for key, view in sticky.items():
            self._fill(self._card(key, view["tab"]), view)

    def _keep(self, panel: Panel, clear_port: bool = False) -> None:
        if not panel.ident:
            return
        _tab, _slot, title = _place(panel.ident)
        key = f"{_tab}:{_slot}"
        with self.ui_lock:
            prev = dict(self.sticky.get(key, {}))
        if clear_port:
            prev["port"] = ""
            if "title" not in prev:
                prev["title"] = title
            if "state" not in prev:
                prev["state"] = "online"
            if "tx" not in prev:
                prev["tx"] = panel.tx
            if "on" not in prev:
                prev["on"] = True
        else:
            if panel.is_rmp and panel.have and not panel.switch_on:
                freq = "aus"
            elif panel.tx:
                freq = panel.tx
            else:
                freq = prev.get("tx", "")
            prev.update({
                "title": title,
                "port": panel.port,
                "state": "online",
                "tx": freq,
                "on": True,
            })
        prev["tab"] = _tab
        with self.ui_lock:
            self.sticky[key] = prev

    def _fill(self, card: dict, view: dict) -> None:
        on = bool(view.get("on"))
        card["bar"].configure(bg=_LIVE if on else _OFF)
        card["title"].configure(text=view.get("title") or "RMP")
        card["port"].configure(text=view.get("port") or "")
        state = view.get("state") or ("online" if on else "offline")
        card["state"].configure(text=state, fg=_LIVE if state == "online" else _OFF)
        freq = view.get("tx") or ""
        card["tx"].configure(text=freq, fg=_OFF if freq in ("", "aus") else _AMBER)

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    PanelMain().run()

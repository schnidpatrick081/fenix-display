"""Lightweight Runway Awareness & Advisory System (VRAAS).

Runs on background threads so the Main UI / WebView2 never freezes.
Live position comes from the local preview server. No SetParent / WASM.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Defaults. Override via popout_presets.json -> "vraas" (host, port, protocol, path).
VRAAS_HOST = "127.0.0.1"
VRAAS_PORT = 8765
VRAAS_PROTOCOL = "http"
VRAAS_PATH = "/api/live/state"
VRAAS_POLL_SEC = 0.5
VRAAS_RECONNECT_SEC = 2.0


@dataclass
class FlightSample:
    """Flight snapshot filled by the local server or set_flight_provider()."""

    lat: float | None = None
    lon: float | None = None
    alt_ft: float | None = None
    agl_ft: float | None = None
    gs_kt: float | None = None
    on_ground: bool | None = None
    runway_id: str | None = None
    runway_remain_m: float | None = None
    runway_available_m: float | None = None
    approaching_rwy: bool = False
    on_runway: bool = False
    runway_too_short: bool = False
    autobrake_off: bool = False
    speedbrake: bool = False
    max_brakes: bool = False
    unstable: bool = False
    too_fast: bool = False
    overrun: bool = False
    flaps: bool = False
    caution_taxiway: bool = False


FlightProvider = Callable[[], FlightSample]


@dataclass
class VraasState:
    phase: str = "STANDBY"
    message: str = "No runway advisory"
    runway_id: str = "—"
    rem_dist_m: float | None = None
    last_callout: str = ""
    callout_id: str = ""
    callout_kind: str = ""
    spoken: str = ""
    ok: bool = True
    link: str = "down"
    link_url: str = ""
    ts: float = field(default_factory=time.time)


def _presets_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "MyOwnA320" / "popout_presets.json"


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value) > 0.5
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n"):
        return False
    return None


def _flatten(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}
    nested = ("data", "flight", "position", "aircraft", "state", "vraas")
    for key, value in payload.items():
        if isinstance(value, dict) and str(key).lower() in nested:
            for inner_key, inner_val in value.items():
                out.setdefault(str(inner_key), inner_val)
        else:
            out.setdefault(str(key), value)
    return out


def _pick(data: dict[str, Any], *keys: str) -> Any:
    lower = {str(k).lower(): v for k, v in data.items()}
    for key in keys:
        if key.lower() in lower:
            value = lower[key.lower()]
            if value is not None and value != "":
                return value
    return None


_SMALL = (
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_RUNWAY_SIDE = {"L": "left", "R": "right", "C": "center"}
_REM_GATES = (3000, 2000, 1500, 1000, 500)
_GATE_BAND_M = 80.0
_WARNINGS = (
    ("overrun", "OVERRUN / GO AROUND", "Overrun. Go around."),
    ("too_fast", "TOO FAST", "Too fast."),
    ("unstable", "UNSTABLE", "Unstable."),
    ("runway_too_short", "RUNWAY TOO SHORT", "Runway too short."),
    ("max_brakes", "MAX BRAKES / MAX REVERSE", "Max brakes. Max reverse."),
    ("speedbrake", "SPEEDBRAKE", "Speedbrake."),
    ("flaps", "FLAPS", "Flaps."),
    ("autobrake_off", "AUTOBRAKE OFF", "Autobrake off."),
    ("caution_taxiway", "CAUTION ON TAXIWAY", "Caution. On taxiway."),
)


def _python_exe() -> str:
    import shutil
    from pathlib import Path

    found = shutil.which("python")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312" / "python.exe"
    if local.is_file():
        return str(local)
    return "python"


def _write_callout(text: str, path: str) -> None:
    """English neural voice, one finished recording, so the words stay clear."""
    import subprocess

    subprocess.run(
        [
            _python_exe(),
            "-m",
            "edge_tts",
            "--voice",
            "en-US-JennyNeural",
            "--rate=-6%",
            "--text",
            text,
            "--write-media",
            path,
        ],
        check=True,
        capture_output=True,
        timeout=30,
        creationflags=0x08000000,
    )


def _play_mp3(path: str) -> None:
    import ctypes

    winmm = ctypes.windll.winmm
    winmm.mciSendStringW("close vraas", None, 0, None)
    opened = winmm.mciSendStringW(f'open "{path}" type mpegvideo alias vraas', None, 0, None)
    if opened:
        raise RuntimeError(f"audio open {opened}")
    played = winmm.mciSendStringW("play vraas", None, 0, None)
    if played:
        raise RuntimeError(f"audio play {played}")


def speak_number(value: int) -> str:
    number = max(0, int(value))
    if number < 20:
        return _SMALL[number]
    if number < 100:
        ten, rest = divmod(number, 10)
        return _TENS[ten] if rest == 0 else f"{_TENS[ten]} {_SMALL[rest]}"
    if number < 1000:
        hundreds, rest = divmod(number, 100)
        head = f"{_SMALL[hundreds]} hundred"
        return head if rest == 0 else f"{head} {speak_number(rest)}"
    thousands, rest = divmod(number, 1000)
    head = f"{speak_number(thousands)} thousand"
    return head if rest == 0 else f"{head} {speak_number(rest)}"


def speak_runway(ident: str) -> str:
    """07 -> zero seven, 27L -> two seven left."""
    raw = (ident or "").upper().replace("RWY", "").replace("-", "").replace(" ", "")
    side = ""
    if raw.endswith(tuple(_RUNWAY_SIDE)):
        side = _RUNWAY_SIDE[raw[-1]]
        raw = raw[:-1]
    digits = [_SMALL[int(ch)] for ch in raw if ch.isdigit()]
    spoken = " ".join(digits)
    if side:
        spoken = f"{spoken} {side}".strip()
    return spoken


def _warn_flag(value: Any) -> bool:
    """True only for an explicit warning, not for a flap angle or lever position."""
    flag = _as_bool(value)
    return bool(flag)


def _remain_gate(meters: float) -> int | None:
    """Nearest remaining-distance mark. The band is wide enough for one poll."""
    distance = float(meters)
    for gate in _REM_GATES:
        if abs(distance - gate) <= _GATE_BAND_M:
            return gate
    return None


def sample_from_payload(payload: Any) -> FlightSample:
    """Map flexible server field names onto the flight placeholder."""
    data = _flatten(payload)
    lat = _as_float(_pick(data, "lat", "latitude", "lat_deg", "latitude_deg"))
    lon = _as_float(_pick(data, "lon", "lng", "long", "longitude", "lon_deg"))
    alt = _as_float(_pick(
        data, "alt_ft", "altitude", "alt", "altitude_ft", "indicated_altitude", "baro_alt",
    ))
    agl = _as_float(_pick(data, "agl_ft", "agl", "radio_alt", "radioAlt", "radio_altitude"))
    gs = _as_float(_pick(
        data, "gs_kt", "groundspeed", "ground_speed", "groundSpeed", "gs", "speed",
    ))
    on_ground = _as_bool(_pick(data, "on_ground", "onGround", "simOnGround", "onground"))
    runway = _pick(
        data,
        "runway",
        "runway_id",
        "runwayId",
        "runway_ident",
        "runwayIdent",
        "landing_runway",
        "landingRunway",
        "arrival_runway",
        "arrivalRunway",
        "rwy",
        "rwy_id",
        "rwyId",
    )
    runway_id = str(runway).strip().upper() if runway not in (None, "") else None
    remain = _as_float(_pick(
        data,
        "remaining_distance",
        "remainingDistance",
        "runway_remaining",
        "runwayRemaining",
        "rwy_remaining",
        "rwyRemaining",
        "runway_remain_m",
        "rem_dist_m",
        "rem_dist",
        "distance_remaining",
        "distanceRemaining",
        "remain_distance",
        "remainDistance",
        "remain_m",
    ))
    available = _as_float(_pick(
        data,
        "meters_available",
        "metersAvailable",
        "runway_available_m",
        "available_m",
        "distance_available",
        "available_distance",
    ))
    autobrake = _pick(data, "autobrake", "autoBrake", "autobrake_mode")
    autobrake_off = _warn_flag(_pick(
        data, "autobrake_off", "autobrakeOff", "no_autobrake",
    )) or (isinstance(autobrake, str) and autobrake.strip().lower() in ("off", "disarmed", "none"))
    explicit_on = _as_bool(_pick(data, "on_runway", "onRunway", "on_rwy"))
    explicit_app = _as_bool(_pick(
        data, "approaching_rwy", "approachingRwy", "approaching", "on_approach",
    ))
    on_runway = bool(explicit_on) or (on_ground is True and bool(runway_id))
    approaching = bool(explicit_app) or (
        not on_runway and bool(runway_id) and on_ground is False
    )
    return FlightSample(
        lat=lat,
        lon=lon,
        alt_ft=alt,
        agl_ft=agl,
        gs_kt=gs,
        on_ground=on_ground,
        runway_id=runway_id,
        runway_remain_m=remain,
        runway_available_m=available,
        approaching_rwy=approaching,
        on_runway=on_runway,
        runway_too_short=_warn_flag(_pick(
            data, "runway_too_short", "runwayTooShort", "too_short",
        )),
        autobrake_off=autobrake_off,
        speedbrake=_warn_flag(_pick(
            data, "speedbrake_warn", "speedbrakeWarn", "speedbrake_not_deployed",
        )),
        max_brakes=_warn_flag(_pick(
            data, "max_brakes", "maxBrakes", "max_reverse", "maxReverse",
        )),
        unstable=_warn_flag(_pick(data, "unstable", "approach_unstable", "unstable_approach")),
        too_fast=_warn_flag(_pick(data, "too_fast", "tooFast")),
        overrun=_warn_flag(_pick(data, "overrun", "go_around", "goAround")),
        flaps=_warn_flag(_pick(data, "flaps_warn", "flapsWarn", "caution_flaps")),
        caution_taxiway=_warn_flag(_pick(
            data, "on_taxiway", "onTaxiway", "caution_taxiway", "cautionTaxiway",
        )),
    )


class VraasEngine:
    def __init__(self, *, link: bool = True, speak: bool = True) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._net: threading.Thread | None = None
        self._speech: threading.Thread | None = None
        self._speech_q: queue.Queue[tuple[str, str]] = queue.Queue()
        self._provider: FlightProvider | None = None
        self._state = VraasState()
        self._sample = FlightSample()
        self._test_armed = False
        self._test_until = 0.0
        self._fired: set[str] = set()
        self._was_on_runway = False
        self._off_runway_samples = 0
        self._poster = ""
        self._warn_key = ""
        self._warn_quiet = 0
        self._link_enabled = bool(link)
        self._speak = bool(speak)
        self._link_up = False
        self._link_announced = False
        self._host = VRAAS_HOST
        self._port = VRAAS_PORT
        self._protocol = VRAAS_PROTOCOL
        self._path = VRAAS_PATH
        self.configure_from_presets()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="vraas-engine", daemon=True)
        self._thread.start()
        if self._link_enabled and (self._net is None or not self._net.is_alive()):
            self._net = threading.Thread(target=self._net_loop, name="vraas-link", daemon=True)
            self._net.start()
        if self._speak and (self._speech is None or not self._speech.is_alive()):
            self._speech = threading.Thread(target=self._speech_loop, name="vraas-voice", daemon=True)
            self._speech.start()

    def stop(self) -> None:
        self._stop.set()

    def configure(
        self,
        host: str | None = None,
        port: int | None = None,
        protocol: str | None = None,
        path: str | None = None,
    ) -> str:
        """Point the background client at the local preview server."""
        with self._lock:
            if host:
                self._host = str(host).strip() or VRAAS_HOST
            if port:
                try:
                    self._port = int(port)
                except (TypeError, ValueError):
                    self._port = VRAAS_PORT
            proto = str(protocol or self._protocol or VRAAS_PROTOCOL).strip().lower()
            self._protocol = proto if proto in ("http", "https") else VRAAS_PROTOCOL
            raw_path = str(path or self._path or VRAAS_PATH).strip() or VRAAS_PATH
            if not raw_path.startswith("/"):
                raw_path = "/" + raw_path
            self._path = raw_path
            url = self._url_locked()
        return url

    def configure_from_presets(self, presets: dict | None = None) -> str:
        data = presets
        if data is None:
            try:
                raw = json.loads(_presets_path().read_text(encoding="utf-8"))
                data = raw if isinstance(raw, dict) else {}
            except Exception:
                data = {}
        slot = data.get("vraas") if isinstance(data, dict) else None
        slot = slot if isinstance(slot, dict) else {}
        return self.configure(
            host=str(slot.get("host") or VRAAS_HOST),
            port=int(slot.get("port") or VRAAS_PORT),
            protocol=str(slot.get("protocol") or VRAAS_PROTOCOL),
            path=str(slot.get("path") or VRAAS_PATH),
        )

    def set_flight_provider(self, provider: FlightProvider | None) -> None:
        """Optional override. When set, the HTTP link is not used for samples."""
        with self._lock:
            self._provider = provider

    def status(self) -> dict[str, Any]:
        with self._lock:
            s = self._state
            return {
                "ok": s.ok,
                "phase": s.phase,
                "message": s.message,
                "runway_id": s.runway_id,
                "rem_dist_m": s.rem_dist_m,
                "last_callout": s.last_callout,
                "callout_id": s.callout_id,
                "callout_kind": s.callout_kind,
                "link": s.link,
                "link_url": s.link_url,
                "ts": s.ts,
            }

    def test_callout(self) -> dict[str, Any]:
        """Non-blocking spoken test callout. Does not touch the UI thread."""
        self._test_armed = True
        label = "APPROACHING 07"
        spoken = "Approaching zero seven"
        if self._speech is None or not self._speech.is_alive():
            self._speech = threading.Thread(target=self._speech_loop, name="vraas-voice", daemon=True)
            self._speech.start()
        self._play_callout(spoken, "info")
        with self._lock:
            self._test_until = time.time() + 6.0
            self._state.phase = "APPROACHING RWY"
            self._state.message = label
            self._state.runway_id = "07"
            self._state.last_callout = label
            self._state.callout_id = "test:approaching-07"
            self._state.callout_kind = "info"
            self._state.spoken = ""
            self._state.ts = time.time()
        return {"ok": True, "callout": label, "kind": "info"}

    def _url_locked(self) -> str:
        return f"{self._protocol}://{self._host}:{int(self._port)}{self._path}"

    def _play_callout(self, text: str, kind: str = "info") -> None:
        """Queue speech on the voice thread. Never opens a console."""
        spoken = (text or "").strip() or "Approaching zero seven"
        tone = "warn" if kind == "warn" else "info"
        self._speech_q.put((tone, spoken))

    def _speech_loop(self) -> None:
        """Clear English voice. Each callout is spoken once, as a whole sentence."""
        previous = ""
        while not self._stop.is_set():
            try:
                _kind, spoken = self._speech_q.get(timeout=0.4)
            except queue.Empty:
                continue
            path = os.path.join(os.environ.get("TEMP", "."), f"vraas-{time.time_ns()}.mp3")
            try:
                _write_callout(spoken, path)
                _play_mp3(path)
                if previous and os.path.isfile(previous):
                    try:
                        os.remove(previous)
                    except OSError:
                        pass
                previous = path
            except Exception as exc:
                print("VRAAS Stimme:", exc, flush=True)
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except OSError:
                    pass

    def _fetch(self, url: str) -> FlightSample | None:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            raw = resp.read()
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        return sample_from_payload(payload)

    def _net_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                url = self._url_locked()
                provider = self._provider
                was_up = self._link_up
            if provider is not None:
                self._stop.wait(VRAAS_RECONNECT_SEC)
                continue
            sample: FlightSample | None = None
            try:
                sample = self._fetch(url)
                up = True
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
                up = False
            with self._lock:
                self._link_up = up
                if up and sample is not None:
                    self._sample = sample
                self._state.link = "up" if up else "down"
                self._state.link_url = url
            if up and not was_up:
                print(f"VRAAS: verbunden mit {url}", flush=True)
                self._link_announced = True
            elif was_up and not up:
                print(
                    f"VRAAS: Verbindung unterbrochen ({url}), neuer Versuch in {VRAAS_RECONNECT_SEC:.0f} s",
                    flush=True,
                )
            elif not up and not self._link_announced:
                print(
                    f"VRAAS: {url} noch nicht erreichbar, neuer Versuch in {VRAAS_RECONNECT_SEC:.0f} s",
                    flush=True,
                )
                self._link_announced = True
            self._stop.wait(VRAAS_POLL_SEC if up else VRAAS_RECONNECT_SEC)

    def _read_flight(self) -> FlightSample:
        with self._lock:
            provider = self._provider
            cached = self._sample
        if provider is None:
            return cached
        try:
            sample = provider()
            return sample if isinstance(sample, FlightSample) else FlightSample()
        except Exception:
            return FlightSample()

    def _sync_rollout(self, sample: FlightSample, rwy: str) -> None:
        """Forget a rollout only after the aircraft has clearly left the runway.

        One jittery on-ground sample must not re-arm the same callouts.
        """
        if rwy in ("", "—"):
            self._fired.clear()
            self._poster = ""
            self._was_on_runway = False
            self._off_runway_samples = 0
            return
        if sample.on_runway:
            self._fired = {
                key for key in self._fired
                if key.endswith(f":{rwy}") or f":{rwy}:" in key
            }
            self._off_runway_samples = 0
            self._was_on_runway = True
            return
        if not self._was_on_runway:
            return
        self._off_runway_samples += 1
        if self._off_runway_samples < 3:
            return
        self._fired.clear()
        self._poster = ""
        self._was_on_runway = False
        self._off_runway_samples = 0

    def _arm(self, key: str) -> bool:
        if key in self._fired:
            return False
        self._fired.add(key)
        return True

    def _gates_fired(self, rwy: str) -> bool:
        prefix = f"rem:{rwy}:"
        return any(key.startswith(prefix) for key in self._fired)

    def _last_gate_message(self, rwy: str) -> str:
        prefix = f"rem:{rwy}:"
        fired = []
        for key in self._fired:
            if key.startswith(prefix):
                try:
                    fired.append(int(key.rsplit(":", 1)[1]))
                except ValueError:
                    continue
        if not fired:
            return ""
        return f"{min(fired)} REMAINING"

    def _active_warning(self, sample: FlightSample, rwy: str) -> tuple[str, str, str, str] | None:
        found: tuple[str, str, str] | None = None
        for key, label, phrase in _WARNINGS:
            if getattr(sample, key, False):
                found = (key, label, phrase)
                break
        if found is not None:
            key, label, phrase = found
            self._warn_quiet = 0
            self._warn_key = key
            return label, phrase, "warn", f"warn:{key}:{rwy}"
        if self._warn_key:
            self._warn_quiet += 1
            if self._warn_quiet >= 3:
                self._warn_key = ""
                self._warn_quiet = 0
        return None

    def _info_callout(
        self,
        sample: FlightSample,
        rwy: str,
        spoken_rwy: str,
        rem: float | None,
    ) -> tuple[str, str, str, str, str] | None:
        """One-shot info callouts. A gate stays consumed if the distance wobbles."""
        if rwy == "—":
            return None
        if sample.on_runway and f"on:{rwy}" not in self._fired:
            self._arm(f"on:{rwy}")
            label = f"ON RUNWAY {rwy}"
            return "ON RWY", label, f"On runway {spoken_rwy}".strip(), "info", f"on:{rwy}"
        if sample.on_runway and rem is not None:
            gate = _remain_gate(rem)
            if gate is not None and self._arm(f"rem:{rwy}:{gate}"):
                label = f"{gate} REMAINING"
                return "REM DIST", label, f"{speak_number(gate)} remaining", "info", f"rem:{rwy}:{gate}"
            return None
        if sample.on_runway and sample.runway_available_m is not None and self._arm(f"avail:{rwy}"):
            dist = int(round(sample.runway_available_m))
            label = f"{dist} METERS AVAILABLE"
            return "ON RWY", label, f"{speak_number(dist)} meters available", "info", f"avail:{rwy}"
        if sample.approaching_rwy and not sample.on_runway and self._arm(f"app:{rwy}"):
            label = f"APPROACHING {rwy}"
            return "APPROACHING RWY", label, f"Approaching {spoken_rwy}".strip(), "info", f"app:{rwy}"
        return None

    def _evaluate(self, sample: FlightSample) -> VraasState:
        with self._lock:
            link = "up" if self._link_up or self._provider is not None else "down"
            link_url = self._url_locked()
            last = self._state.last_callout
            test_until = float(getattr(self, "_test_until", 0) or 0)
        if time.time() < test_until:
            with self._lock:
                held = self._state
                return VraasState(
                    phase=held.phase or "APPROACHING RWY",
                    message=held.message or "APPROACHING 07",
                    runway_id=held.runway_id or "07",
                    rem_dist_m=held.rem_dist_m,
                    last_callout=held.last_callout or held.message,
                    callout_id=held.callout_id or "test:approaching-07",
                    callout_kind=held.callout_kind or "info",
                    spoken="",
                    ok=True,
                    link=link,
                    link_url=link_url,
                )
        if self._test_armed and sample.lat is None and not sample.on_runway and not sample.approaching_rwy:
            with self._lock:
                st = VraasState(
                    phase=self._state.phase or "APPROACHING RWY",
                    message=self._state.message or "VRAAS test",
                    runway_id=self._state.runway_id,
                    rem_dist_m=self._state.rem_dist_m,
                    last_callout=last,
                    ok=True,
                    link=link,
                    link_url=link_url,
                )
            return st

        rwy = (sample.runway_id or "—").upper()
        spoken_rwy = speak_runway(rwy) if rwy != "—" else ""
        self._sync_rollout(sample, rwy)
        phase = "STANDBY"
        message = "No runway advisory"
        spoken = ""
        kind = ""
        ident = ""
        rem = sample.runway_remain_m
        if sample.on_runway:
            phase = "REM DIST" if self._gates_fired(rwy) else "ON RWY"
        elif sample.approaching_rwy:
            phase = "APPROACHING RWY"

        warning = self._active_warning(sample, rwy)
        if warning is not None:
            message, spoken, kind, ident = warning
        else:
            callout = self._info_callout(sample, rwy, spoken_rwy, rem)
            if callout is not None:
                phase, message, spoken, kind, ident = callout
                self._poster = message
            elif self._poster and phase != "STANDBY":
                message = self._poster
            elif phase == "APPROACHING RWY" and rwy != "—":
                message = f"APPROACHING {rwy}"
            elif phase == "ON RWY" and rwy != "—":
                message = f"ON RUNWAY {rwy}"
            elif phase == "REM DIST":
                message = self._last_gate_message(rwy) or message

        return VraasState(
            phase=phase,
            message=message,
            runway_id=rwy if rwy != "—" else "—",
            rem_dist_m=rem if sample.on_runway else None,
            last_callout=last,
            callout_id=ident,
            callout_kind=kind,
            spoken=spoken,
            ok=True,
            link=link,
            link_url=link_url,
        )

    def _loop(self) -> None:
        last_id = ""
        while not self._stop.is_set():
            sample = self._read_flight()
            state = self._evaluate(sample)
            with self._lock:
                self._state = state
            ident = state.callout_id
            warn_hold = bool(self._warn_key) and self._warn_quiet < 3 and str(last_id).startswith("warn:")
            if self._speak and ident and ident != last_id and state.spoken:
                self._play_callout(state.spoken, state.callout_kind or "info")
                with self._lock:
                    self._state.last_callout = state.message
                last_id = ident
            elif not ident and not warn_hold:
                last_id = ""
            if time.time() >= float(getattr(self, "_test_until", 0) or 0):
                self._test_armed = False
            self._stop.wait(VRAAS_POLL_SEC)

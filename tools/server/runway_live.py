"""Runway and remaining distance from the live aircraft position.

The runway list is read once, on a background thread, so the server can
answer while the file is still loading.
"""
from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any

# On the pavement the aircraft has to sit in the runway, not on a parallel taxiway.
_ON_LATERAL_M = 42.0
_ON_BEFORE_M = 25.0
_ON_PAST_M = 40.0
# Short final only. Far airports and a wide taxi corridor stay out.
_APP_LATERAL_M = 70.0
_APP_MAX_M = 6500.0
_HEADING_GATE_DEG = 22.0
_RADIO_MAX_FT = 2500.0
_CELL_DEG = 0.5

_lock = threading.Lock()
_runways: list[dict[str, Any]] = []
_grid: dict[tuple[int, int], list[int]] = {}
_loaded = False


def start_load(path: Path) -> None:
    """Load runways.json without holding up the caller."""
    threading.Thread(
        target=_load,
        args=(Path(path),),
        name="runways-json",
        daemon=True,
    ).start()


def load_records(records: list[dict[str, Any]]) -> int:
    """Replace the in-memory list. Used by the file loader and by tests."""
    parsed: list[dict[str, Any]] = []
    for raw in records:
        item = _normalize(raw)
        if item is not None:
            parsed.append(item)
    grid: dict[tuple[int, int], list[int]] = {}
    for index, item in enumerate(parsed):
        key = _cell(item["start_lat"], item["start_lon"])
        grid.setdefault(key, []).append(index)
    with _lock:
        global _runways, _grid, _loaded
        _runways = parsed
        _grid = grid
        _loaded = True
    return len(parsed)


def apply_runway(data: dict[str, Any]) -> None:
    """Write runway and remaining_distance onto one live sample."""
    lat = _num(data.get("lat"))
    lon = _num(data.get("lon"))
    if lat is None or lon is None:
        _clear(data)
        return
    on_ground = _flag(data.get("onGround")) or _flag(data.get("simOnGround"))
    radio = _num(data.get("radioAlt"))
    if radio is None:
        radio = _num(data.get("agl"))
    if not on_ground and radio is not None and radio > _RADIO_MAX_FT:
        _clear(data)
        return
    course = _course(data)
    with _lock:
        runways = _runways
        grid = _grid
    best: tuple[float, float, dict[str, Any], float, bool] | None = None
    for index in _nearby(grid, lat, lon):
        item = runways[index]
        match = _match(lat, lon, course, on_ground, item)
        if match is None:
            continue
        cross, remain, on_rwy = match
        rank = (cross, abs(remain))
        if best is None or rank < (best[0], best[1]):
            best = (cross, abs(remain), item, remain, on_rwy)
    if best is None:
        _clear(data)
        return
    _cross, _rank, item, remain, on_rwy = best
    data["runway"] = item["ident"]
    data["remaining_distance"] = round(remain, 1)
    data["on_runway"] = on_rwy
    data["approaching_rwy"] = not on_rwy
    if on_rwy:
        data["meters_available"] = round(float(item["length_m"]), 1)
    else:
        data["meters_available"] = None


def _load(path: Path) -> None:
    try:
        if not path.is_file():
            print(f"runways.json fehlt: {path}", flush=True)
            load_records([])
            return
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("runways") if isinstance(raw, dict) else raw
        count = load_records(list(rows or []))
        print(f"runways.json: {count} Pisten", flush=True)
    except Exception as exc:
        print(f"runways.json: {exc}", flush=True)
        load_records([])


def _normalize(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    ident = str(raw.get("ident") or "").strip().upper().replace(" ", "")
    if len(ident) < 2:
        return None
    try:
        start_lat = float(raw["start_lat"])
        start_lon = float(raw["start_lon"])
        end_lat = float(raw["end_lat"])
        end_lon = float(raw["end_lon"])
    except (KeyError, TypeError, ValueError):
        return None
    east, north = _offset_m(start_lat, start_lon, end_lat, end_lon)
    length = math.hypot(east, north)
    if length < 250.0:
        return None
    heading = _num(raw.get("heading_deg"))
    if heading is None:
        heading = (math.degrees(math.atan2(east, north)) + 360.0) % 360.0
    return {
        "ident": ident,
        "airport": str(raw.get("airport") or "").strip().upper(),
        "start_lat": start_lat,
        "start_lon": start_lon,
        "end_lat": end_lat,
        "end_lon": end_lon,
        "heading_deg": float(heading) % 360.0,
        "length_m": length,
        "ux": east / length,
        "uy": north / length,
    }


def _match(
    lat: float,
    lon: float,
    course: float | None,
    on_ground: bool,
    item: dict[str, Any],
) -> tuple[float, float, bool] | None:
    east, north = _offset_m(item["start_lat"], item["start_lon"], lat, lon)
    along = east * item["ux"] + north * item["uy"]
    cross = abs(east * -item["uy"] + north * item["ux"])
    if course is not None and _turn(course, item["heading_deg"]) > _HEADING_GATE_DEG:
        return None
    length = float(item["length_m"])
    if on_ground:
        if cross > _ON_LATERAL_M:
            return None
        if along < -_ON_BEFORE_M or along > length + _ON_PAST_M:
            return None
        remain = max(0.0, length - max(0.0, along))
        return cross, remain, True
    if along < -_APP_MAX_M or along > length + _ON_PAST_M:
        return None
    if cross > _APP_LATERAL_M:
        return None
    if along < 0.0:
        return cross, -along, False
    return cross, max(0.0, length - along), False


def _nearby(grid: dict[tuple[int, int], list[int]], lat: float, lon: float) -> list[int]:
    cell = _cell(lat, lon)
    found: list[int] = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            found.extend(grid.get((cell[0] + dx, cell[1] + dy), ()))
    return found


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return (math.floor(lon / _CELL_DEG), math.floor(lat / _CELL_DEG))


def _offset_m(lat0: float, lon0: float, lat1: float, lon1: float) -> tuple[float, float]:
    east = math.radians(lon1 - lon0) * math.cos(math.radians(lat0)) * 6378137.0
    north = math.radians(lat1 - lat0) * 6378137.0
    return east, north


def _course(data: dict[str, Any]) -> float | None:
    gs = _num(data.get("gs"))
    track = _num(data.get("track"))
    heading = _num(data.get("hdg"))
    if heading is None:
        heading = _num(data.get("heading"))
    if gs is not None and gs >= 40.0 and track is not None:
        return track % 360.0
    if heading is not None:
        return heading % 360.0
    if track is not None:
        return track % 360.0
    return None


def _turn(left: float, right: float) -> float:
    return abs((left - right + 180.0) % 360.0 - 180.0)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value) if value is not None else False


def _clear(data: dict[str, Any]) -> None:
    data["runway"] = None
    data["remaining_distance"] = None
    data["meters_available"] = None
    data["on_runway"] = False
    data["approaching_rwy"] = False

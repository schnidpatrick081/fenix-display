"""VRAAS entry / wiring helper.

The live UI is opened from the Fenix Display Main (display_launcher).
create_engine() starts a background client against the local preview
server (host/port/protocol in popout_presets.json, default
http://127.0.0.1:8765/api/live/state). No SetParent / WASM.

Example:
    from vraas_engine import VraasEngine, FlightSample

    eng = VraasEngine()
    eng.configure(host="127.0.0.1", port=8765, protocol="http")
    eng.start()
"""
from __future__ import annotations

from vraas_engine import FlightSample, VraasEngine

__all__ = ["FlightSample", "VraasEngine", "create_engine"]


def create_engine() -> VraasEngine:
    eng = VraasEngine()
    eng.configure_from_presets()
    eng.start()
    return eng


if __name__ == "__main__":
    e = create_engine()
    print(e.test_callout())
    print(e.status())

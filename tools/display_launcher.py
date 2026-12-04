"""Startpunkt an der alten Stelle. Der Launcher liegt in tools/launcher/."""
import runpy
from pathlib import Path

runpy.run_path(
    str(Path(__file__).resolve().parent / "launcher" / "display_launcher.py"),
    run_name="__main__",
)

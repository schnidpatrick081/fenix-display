"""Desktop program. Python and pages come from the installed package, not from the copy inside the exe."""
import importlib.util
import os
import sys
from pathlib import Path


def _package() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "MyOwnA320" / "package"


class _PackageSourceFinder:
    """Load .py files from the installed package before the copy baked into the exe."""

    def __init__(self, package: Path):
        self.package = package.resolve()

    def find_spec(self, fullname, path, target=None):
        if path is not None or "." in fullname:
            return None
        for entry in list(sys.path):
            try:
                py = Path(entry) / f"{fullname}.py"
            except TypeError:
                continue
            if not py.is_file():
                continue
            try:
                py.resolve().relative_to(self.package)
            except ValueError:
                continue
            return importlib.util.spec_from_file_location(fullname, py)
        return None


def _prefer_package(package: Path) -> None:
    launcher = package / "tools" / "launcher"
    server = package / "tools" / "server"
    if launcher.is_dir():
        sys.path.insert(0, str(launcher))
    if server.is_dir():
        sys.path.insert(0, str(server))
    sys.meta_path.insert(0, _PackageSourceFinder(package))


def main() -> None:
    package = _package()
    if (package / "tools" / "launcher" / "display_launcher.py").is_file():
        os.chdir(package)
        _prefer_package(package)
    import runpy
    launcher = package / "tools" / "launcher"
    if "--install-update" in sys.argv and (launcher / "update_popup.py").is_file():
        runpy.run_path(str(launcher / "update_popup.py"), run_name="__main__")
        return
    script = launcher / "display_launcher.py"
    if script.is_file():
        runpy.run_path(str(script), run_name="__main__")
        return
    import display_launcher
    display_launcher.main()


if __name__ == "__main__":
    main()

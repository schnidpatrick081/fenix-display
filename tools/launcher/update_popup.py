"""Install window. The page asks for status, so the bar cannot crash the window."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HTML = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8"/>
<title>A320 Display Installation</title>
<style>
  html, body { margin: 0; height: 100%; background: #0c1018; color: #e8eef6;
    font: 16px/1.45 Segoe UI, sans-serif; }
  main { box-sizing: border-box; height: 100%; padding: 18px 22px 16px;
    display: flex; flex-direction: column; gap: 12px; }
  .head { display: flex; align-items: center; gap: 12px; }
  img { width: 46px; height: 46px; border-radius: 10px; background: #101820; }
  h1 { margin: 0; font-size: 20px; }
  #msg { margin: 0; min-height: 3.2em; white-space: pre-wrap; }
  .track { height: 12px; background: #1c2633; border-radius: 8px; overflow: hidden; }
  #bar { height: 100%; width: 0%; background: #1d6fe0; transition: width .15s linear; }
  button { align-self: flex-end; min-width: 120px; height: 36px; border: 0;
    border-radius: 6px; background: #1d6fe0; color: white; font: 600 15px Segoe UI, sans-serif; }
  button:disabled { background: #2a3340; color: #8ea0b5; }
</style>
</head>
<body>
<main>
  <div class="head">
    <img id="logo" alt="A320 Display" src="__LOGO__"/>
    <h1>A320 Display</h1>
  </div>
  <p id="msg">Installation wird vorbereitet.</p>
  <div class="track"><div id="bar"></div></div>
  <button id="ok" type="button" disabled>OK</button>
</main>
<script>
  const ok = document.getElementById("ok");
  const msg = document.getElementById("msg");
  const bar = document.getElementById("bar");
  ok.onclick = () => window.pywebview.api.confirm();
  async function tick() {
    try {
      const s = await window.pywebview.api.status();
      if (s) {
        msg.textContent = s.text || "";
        bar.style.width = Math.max(0, Math.min(100, Number(s.percent) || 0)) + "%";
        ok.disabled = !s.ready;
        if (s.ready) return;
      }
    } catch (e) {}
    setTimeout(tick, 150);
  }
  window.addEventListener("pywebviewready", tick);
</script>
</body>
</html>
"""


def _logo_data() -> str:
    path = Path(__file__).resolve().parent / "logo.png"
    if not path.is_file():
        return ""
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _paint_icon(win) -> None:
    """Title-bar logo. The page image is separate."""
    time.sleep(0.4)
    ico = Path(os.environ.get("LOCALAPPDATA") or "") / "MyOwnA320" / "scheibe.ico"
    if not ico.is_file() or os.name != "nt":
        return
    native = getattr(win, "native", None)
    if native is None:
        return
    try:
        hwnd = int(native.Handle.ToInt64())
    except Exception:
        return
    if not hwnd:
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
    big = user32.LoadImageW(None, str(ico), 1, 32, 32, 0x10)
    small = user32.LoadImageW(None, str(ico), 1, 16, 16, 0x10)
    if big:
        user32.SendMessageW(hwnd, 0x0080, 1, big)
    if small:
        user32.SendMessageW(hwnd, 0x0080, 0, small)


def _close_other_program() -> None:
    """Close the running Main and every display. This install window stays."""
    keep = {os.getpid()}
    try:
        keep.add(os.getppid())
    except Exception:
        pass
    flags = 0x08000000
    try:
        import ctypes

        user32 = ctypes.windll.user32

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            title = buf.value or ""
            if title == "A320 Display Installation":
                return True
            if (
                title == "Fenix Display"
                or title.startswith("Fenix Display ")
                or title.startswith("Fenix Display —")
                or title.startswith("MyOwnA320")
            ):
                user32.PostMessageW(int(hwnd), 0x0010, 0, 0)
            return True

        user32.EnumWindows(_enum, 0)
    except Exception:
        pass
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='Fenix Display.exe'\" | "
        "Select-Object -ExpandProperty ProcessId; "
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
        "Where-Object { $_.CommandLine -like '*edge_profiles*' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        raw = subprocess.check_output(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            timeout=12,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        ).decode("utf-8", "replace")
    except Exception:
        raw = ""
    for line in raw.splitlines():
        pid = line.strip()
        if not pid.isdigit() or int(pid) in keep:
            continue
        subprocess.run(
            ["taskkill", "/PID", pid, "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            creationflags=flags,
        )


def _count_installed() -> int:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    root = Path(base) / "MyOwnA320" / "package" / "tools"
    count = 0
    if not root.is_dir():
        return 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        count += 1
    return count


class InstallApi:
    def __init__(self, url: str, version: str):
        self.url = url
        self.version = version
        self.win = None
        self._done = False
        self._started = False
        self._lock = threading.Lock()
        self.text = "Installation wird vorbereitet."
        self.percent = 2
        self.files = 0

    def status(self):
        with self._lock:
            return {
                "text": self.text,
                "percent": self.percent,
                "ready": self._done,
                "files": self.files,
            }

    def _set(self, text: str, percent: int, ready: bool = False, files: int | None = None) -> None:
        with self._lock:
            self.text = text
            self.percent = max(0, min(100, int(percent)))
            if files is not None:
                self.files = files
            if ready:
                self._done = True

    def begin(self):
        self._start_once()
        return {"ok": True}

    def _start_once(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._run, name="install", daemon=True).start()

    def _on_progress(self, done: int, total: int, phase: str) -> None:
        total = max(int(total or 0), 1)
        done = max(0, int(done or 0))
        if phase == "download":
            self._set("Download läuft.", 8 + int(57 * min(done, total) / total))
            return
        self.files = total
        self._set(f"{done} von {total} Dateien", 68 + int(27 * min(done, total) / total), files=total)

    def _run(self):
        try:
            self._set("Main und Fenster werden geschlossen.", 6)
            _close_other_program()
            self._set("Die Dateien werden geladen.", 8)
            from updater import apply_update

            result = apply_update(self.url, version=self.version, on_progress=self._on_progress)
        except Exception:
            self._set("Installation fehlgeschlagen.", self.percent)
            return
        if not result.get("ok"):
            self._set("Installation fehlgeschlagen.", self.percent)
            return
        count = int(result.get("files") or 0)
        if count <= 0:
            count = _count_installed()
        if count <= 0 or _package_stamp() != self.version or not _package_has_code():
            self._set("Installation fehlgeschlagen.\nDie Dateien sind nicht angekommen.", self.percent)
            return
        self._set(
            f"Version {self.version} ist installiert.\n{count} Dateien wurden geschrieben.\nOK startet A320 Display.",
            100,
            ready=True,
            files=count,
        )

    def confirm(self):
        if not self._done:
            return {"ok": False}
        exe = sys.executable
        flags = 0x00000008 | 0x00000200 | 0x01000000 | 0x08000000
        subprocess.Popen(
            "cmd.exe /c ping -n 2 127.0.0.1 >nul & start \"\" " + subprocess.list2cmdline([exe]),
            cwd=str(Path(exe).resolve().parent),
            close_fds=True,
            creationflags=flags,
        )

        def _leave():
            time.sleep(0.3)
            os._exit(0)

        threading.Thread(target=_leave, daemon=True).start()
        return {"ok": True}


def _package_stamp() -> str:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "MyOwnA320" / "package" / "tools" / "launcher" / "build_stamp.txt"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _package_has_code() -> bool:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "MyOwnA320" / "package" / "tools" / "launcher" / "updater.py"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return "releases.atom" in text


def _expose_webview_dlls() -> None:
    mei = getattr(sys, "_MEIPASS", None)
    if not mei:
        return
    lib = Path(mei) / "webview" / "lib"
    if not lib.is_dir():
        return
    import shutil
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


def _tell(text: str) -> None:
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "A320 Display", 0x40)


def main() -> None:
    """Install from GitHub without a second window. That window is what crashed."""
    args = sys.argv[sys.argv.index("--install-update") + 1 :]
    url = args[0] if args else ""
    version = args[1] if len(args) > 1 else ""
    api = InstallApi(url, version)
    try:
        api._run()
    except Exception:
        api._set("Installation fehlgeschlagen.", api.percent)
    _tell(api.text or "Installation fehlgeschlagen.")
    if api._done:
        api.confirm()


if __name__ == "__main__":
    main()

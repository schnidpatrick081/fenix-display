#!/usr/bin/env python3
"""Additive GitHub Releases updater for MyOwnA320 (non-blocking, protects local layout)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

def _package_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "MyOwnA320" / "package"


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        root = _package_dir()
        if (root / "tools" / "server" / "preview_server.py").is_file():
            return root
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


PROJECT = _bundle_root()
LAUNCHER_DIR = PROJECT / "tools" / "launcher"
CFG_PATH = LAUNCHER_DIR / "updater.json"


def _publish_installed_version(version: str) -> None:
    """Keep Programme und Features on the same number the main window shows."""
    if os.name != "nt":
        return
    text = str(version or "").strip().lstrip("vV")
    if not text:
        return
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{8F3C1A20-7B44-4E1D-9C55-A320D15A0001}_is1"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, text)
    except OSError:
        return


def load_cfg() -> dict:
    if CFG_PATH.is_file():
        return json.loads(CFG_PATH.read_text(encoding="utf-8"))
    return {
        "owner": "YOUR_GITHUB_USER",
        "repo": "my-own-a320",
        "currentVersion": "0.1.0",
        "protectFiles": ["tools/launcher/layout.json", "tools/launcher/updater.json"],
    }


_URL_RE = re.compile(r"https?://\S+", re.I)


def _user_text(text: str) -> str:
    """Text the main window may show. Addresses and the update host stay out."""
    lines = []
    for line in str(text or "").splitlines():
        if "github" in line.lower():
            continue
        line = _URL_RE.sub("", line).strip(" \t-•")
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def _ver_tuple(v: str):
    parts = []
    for p in str(v).lstrip("vV").split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts + [0, 0, 0])[:3]


_token_cache = ""


def warm_auth() -> str:
    """A saved token if one was provided. The update itself needs no login."""
    global _token_cache
    token = os.environ.get("FENIX_UPDATE_TOKEN") or _token_cache or ""
    if token:
        _token_cache = token
    return token


def _request_headers(download: bool = False) -> dict:
    return {
        "User-Agent": "FenixDisplay-Updater",
        "Accept": "application/octet-stream" if download else "application/vnd.github+json",
    }


def _latest_public(owner: str, repo: str) -> dict | None:
    """The file link works on every PC. The version list does not."""
    page = f"https://github.com/{owner}/{repo}/releases.atom"
    try:
        req = urllib.request.Request(page, headers={"User-Agent": "FenixDisplay-Updater"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", "ignore")
    except Exception:
        return None
    tag = ""
    best = ()
    for raw in re.findall(r"Repository/\d+/([^<]+)</id>", text):
        item = raw.strip().lstrip("vV")
        if not item or any(ch in item for ch in " /\\"):
            continue
        key = _ver_tuple(item)
        if key > best:
            tag, best = item, key
    if not tag:
        return None
    name = f"fenix-display-{tag}.zip"
    asset = f"https://github.com/{owner}/{repo}/releases/download/{tag}/{name}"
    return {
        "tag_name": tag,
        "body": "",
        "assets": [{"name": name, "browser_download_url": asset, "url": asset}],
    }


def _fetch_latest_release(owner: str, repo: str) -> dict | None:
    """GitHub only. No simulator, no port, no login, no shared request limit."""
    return _latest_public(owner, repo)


def check_latest(cfg: dict | None = None) -> dict:
    cfg = cfg or load_cfg()
    owner, repo = cfg.get("owner"), cfg.get("repo")
    cur = cfg.get("currentVersion") or "0.0.0"
    if not owner or "YOUR_" in str(owner):
        return {"ok": False, "error": "Update ist noch nicht eingerichtet.", "current": cur}
    data = _fetch_latest_release(str(owner), str(repo))
    if not data:
        return {"ok": False, "error": "Update nicht erreichbar.", "current": cur}
    tag = str(data.get("tag_name") or data.get("name") or "").lstrip("vV")
    newer = _ver_tuple(tag) > _ver_tuple(cur)
    asset = None
    needle = (cfg.get("assetNameContains") or "my-own-a320").lower()
    for a in data.get("assets") or []:
        name = str(a.get("name") or "").lower()
        if name.endswith(".zip") and needle in name:
            asset = a
            break
    if asset is None:
        for a in data.get("assets") or []:
            if str(a.get("name") or "").lower().endswith(".zip"):
                asset = a
                break
    return {
        "ok": True,
        "current": cur,
        "latest": tag,
        "newer": newer,
        "assetName": (asset or {}).get("name"),
        "assetUrl": (asset or {}).get("browser_download_url") or (asset or {}).get("url"),
        "notes": _user_text(data.get("body") or ""),
    }


def load_changelog() -> dict:
    path = LAUNCHER_DIR / "changelog.json"
    if not path.is_file():
        return {"entries": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"entries": []}
    entries = []
    for row in data.get("entries") or []:
        if not isinstance(row, dict):
            continue
        items = row.get("items") if isinstance(row.get("items"), dict) else {}
        clean = {}
        for lang, lines in items.items():
            if not isinstance(lines, list):
                continue
            kept = [_user_text(line) for line in lines]
            kept = [line for line in kept if line]
            if kept:
                clean[str(lang)] = kept
        entries.append({
            "version": str(row.get("version") or ""),
            "date": str(row.get("date") or ""),
            "items": clean,
        })
    return {"entries": entries}


def changelog_view() -> dict:
    """Installed history, plus the notes of a newer package that is not installed yet."""
    local = load_changelog()
    info = check_latest()
    entries = list(local.get("entries") or [])
    notes = _user_text(info.get("notes") or "")
    latest = str(info.get("latest") or "")
    known = {str(row.get("version") or "") for row in entries}
    if info.get("ok") and info.get("newer") and latest and latest not in known and notes:
        entries.insert(0, {
            "version": latest,
            "date": "",
            "pending": True,
            "items": {"de": notes.splitlines(), "en": notes.splitlines()},
        })
    return {
        "ok": True,
        "version": info.get("current") or load_cfg().get("currentVersion") or "0.1.0",
        "entries": entries,
    }


def _wait_other_program() -> None:
    """The main window keeps its files open. Copying starts after it has exited."""
    if os.name != "nt":
        return
    me = os.getpid()
    flags = 0x08000000
    for _ in range(40):
        try:
            raw = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq Fenix Display.exe", "/FO", "CSV", "/NH"],
                timeout=8,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            ).decode("cp850", "replace")
        except Exception:
            return
        busy = False
        for line in raw.splitlines():
            parts = [p.strip().strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[1].isdigit() and int(parts[1]) != me:
                busy = True
                break
        if not busy:
            return
        time.sleep(0.25)


def stage_install(asset_url: str, exe: str, version: str | None = None) -> dict:
    """Download the GitHub zip and leave a script that copies it after this program exits.

    Starting the program to install opens a second window. That window goes black and the program dies.
    """
    tmp = Path(tempfile.mkdtemp(prefix="a320upd_"))
    zpath = tmp / "update.zip"
    try:
        req = urllib.request.Request(asset_url, headers=_request_headers(download=True))
        with urllib.request.urlopen(req, timeout=60) as resp, zpath.open("wb") as out:
            shutil.copyfileobj(resp, out)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": "Update nicht erreichbar."}
    if zpath.stat().st_size < 1000:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": "Update nicht erreichbar."}

    if version:
        try:
            with zipfile.ZipFile(zpath, "r") as zf:
                stamps = [n for n in zf.namelist() if n.replace("\\", "/").endswith("tools/launcher/build_stamp.txt")]
                if stamps:
                    stamp = zf.read(stamps[0]).decode("utf-8", "ignore").strip()
                    if stamp != str(version):
                        shutil.rmtree(tmp, ignore_errors=True)
                        return {"ok": False, "error": "Installation fehlgeschlagen."}
        except Exception:
            pass

    def q(value: str) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    expected = q(version) if version else "''"
    script = tmp / "install.ps1"
    script.write_text(
        "\n".join([
            "$ErrorActionPreference = 'Stop'",
            "$log = Join-Path $env:LOCALAPPDATA 'MyOwnA320\\update.log'",
            "function Log($m) { try { \"$(Get-Date -Format 's') $m\" | Add-Content -LiteralPath $log } catch {} }",
            f"$zip = {q(zpath)}",
            f"$exe = {q(exe)}",
            f"$expected = {expected}",
            "$deadline = (Get-Date).AddMinutes(2)",
            "do {",
            "  $alive = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'Fenix Display' })",
            "  if ($alive.Count -eq 0) { break }",
            "  Start-Sleep -Milliseconds 400",
            "} while ((Get-Date) -lt $deadline)",
            "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'Fenix Display' } | Stop-Process -Force -ErrorAction SilentlyContinue",
            "Start-Sleep -Milliseconds 600",
            "$dest = Join-Path $env:LOCALAPPDATA 'MyOwnA320\\package'",
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null",
            "$out = Join-Path $env:TEMP ('a320-update-out-' + [guid]::NewGuid().ToString('N'))",
            "try {",
            "  Expand-Archive -LiteralPath $zip -DestinationPath $out -Force",
            "$src = $out",
            "if (-not (Test-Path -LiteralPath (Join-Path $out 'tools'))) {",
            "  $dir = Get-ChildItem -LiteralPath $out -Directory | Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'tools') } | Select-Object -First 1",
            "  if ($dir) { $src = $dir.FullName }",
            "}",
            "  Copy-Item -Path (Join-Path $src '*') -Destination $dest -Recurse -Force",
            "  $stampPath = Join-Path $dest 'tools\\launcher\\build_stamp.txt'",
            "  $cfgPath = Join-Path $dest 'tools\\launcher\\updater.json'",
            "  if (-not (Test-Path -LiteralPath $stampPath)) { throw 'build_stamp.txt fehlt.' }",
            "  $stamp = (Get-Content -LiteralPath $stampPath -Raw).Trim()",
            "  if ($expected -ne '' -and $stamp -ne $expected) { throw 'Version ' + $stamp + ' erwartet, ' + $expected + ' geliefert.' }",
            "  if (Test-Path -LiteralPath $cfgPath) {",
            "    $cfg = Get-Content -LiteralPath $cfgPath -Raw | ConvertFrom-Json",
            "    $cfg.currentVersion = $stamp",
            "    [System.IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 6))",
            "  }",
            "  $files = @(Get-ChildItem -LiteralPath $dest -Recurse -File).Count",
            "  if ($files -lt 10) { throw 'Nur ' + $files + ' Dateien kopiert.' }",
            "  Log ('OK ' + $files + ' Dateien, Version ' + $stamp)",
            "} catch {",
            "  $msg = $_.Exception.Message",
            "  Log ('FEHLER: ' + $msg)",
            "  try {",
            "    Add-Type -AssemblyName System.Windows.Forms",
            "    $text = 'Update fehlgeschlagen: ' + $msg + [Environment]::NewLine + [Environment]::NewLine + 'Die alte Version startet.'",
            "    [System.Windows.Forms.MessageBox]::Show($text, 'A320 Display Update') | Out-Null",
            "  } catch {}",
            "}",
            "try { Start-Process -FilePath $exe } catch { Log ('Start fehlgeschlagen: ' + $_.Exception.Message) }",
            "",
        ]),
        encoding="utf-8-sig",
    )
    return {"ok": True, "script": str(script)}


def apply_update(asset_url: str, cfg: dict | None = None, version: str | None = None, on_progress=None) -> dict:
    cfg = cfg or load_cfg()
    packaged = _package_dir()
    if (packaged / "tools" / "launcher" / "updater.json").is_file() or getattr(sys, "frozen", False):
        dest_root = packaged
    else:
        dest_root = PROJECT
    protect = set(cfg.get("protectFiles") or [])
    backups = {}
    for rel in protect:
        p = PROJECT / rel
        if p.is_file():
            backups[rel] = p.read_bytes()
    tmp = Path(tempfile.mkdtemp(prefix="myown_upd_"))
    zpath = tmp / "update.zip"
    try:
        req = urllib.request.Request(asset_url, headers=_request_headers(download=True))
        with urllib.request.urlopen(req, timeout=60) as resp, zpath.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                if on_progress is not None:
                    on_progress(got, total or got, "download")
        with zipfile.ZipFile(zpath, "r") as zf:
            zf.extractall(tmp / "out")
        # find package root (folder containing tools/ or PackageSources/)
        out = tmp / "out"
        roots = [out] + [p for p in out.iterdir() if p.is_dir()]
        src = None
        for r in roots:
            if (r / "tools").is_dir() or (r / "PackageSources").is_dir():
                src = r
                break
        if src is None:
            return {"ok": False, "error": "Installation fehlgeschlagen."}
        dest_root.mkdir(parents=True, exist_ok=True)
        _wait_other_program()
        files = [
            item for item in src.rglob("*")
            if item.is_file() and "__pycache__" not in item.parts and item.suffix.lower() not in {".pyc", ".pyo"}
        ]
        written = 0
        total_files = len(files)
        failed = []
        for item in files:
            rel = item.relative_to(src)
            dest = dest_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            copied = False
            for _try in range(20):
                try:
                    shutil.copy2(item, dest)
                    copied = True
                    break
                except Exception:
                    time.sleep(0.25)
            if copied:
                written += 1
            else:
                failed.append(str(rel).replace("\\", "/"))
            if on_progress is not None:
                on_progress(written, total_files, "copy")
        if failed:
            return {"ok": False, "error": "Installation fehlgeschlagen.", "files": written}
        for cache in dest_root.rglob("__pycache__"):
            if cache.is_dir():
                shutil.rmtree(cache, ignore_errors=True)
        for rel, raw in backups.items():
            if rel.replace("\\", "/").endswith("updater.json"):
                continue
            p = dest_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
        stamp_path = dest_root / "tools" / "launcher" / "build_stamp.txt"
        stamp = stamp_path.read_text(encoding="utf-8").strip() if stamp_path.is_file() else ""
        code_path = dest_root / "tools" / "launcher" / "updater.py"
        code = code_path.read_text(encoding="utf-8") if code_path.is_file() else ""
        cfg["currentVersion"] = stamp or version or cfg.get("currentVersion")
        cfg_path = dest_root / "tools" / "launcher" / "updater.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        if not stamp or "releases.atom" not in code:
            return {"ok": False, "error": "Installation fehlgeschlagen.", "files": written}
        _publish_installed_version(str(cfg.get("currentVersion") or ""))
        return {"ok": True, "installed": True, "version": cfg["currentVersion"], "files": written}
    except Exception:
        return {"ok": False, "error": "Installation fehlgeschlagen."}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "check").lower()
    if cmd == "check":
        print(json.dumps(check_latest(), indent=2))
    elif cmd == "update":
        info = check_latest()
        if not info.get("ok"):
            print(json.dumps(info, indent=2))
            sys.exit(1)
        if not info.get("newer"):
            print(json.dumps({"ok": True, "message": "already up to date", **info}, indent=2))
            return
        if not info.get("assetUrl"):
            print(json.dumps({"ok": False, "error": "Installation fehlgeschlagen."}, indent=2))
            sys.exit(1)
        print(json.dumps(apply_update(info["assetUrl"], version=info.get("latest")), indent=2))
    else:
        print("Usage: python tools/launcher/updater.py [check|update]")


if __name__ == "__main__":
    main()

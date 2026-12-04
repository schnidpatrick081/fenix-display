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
import urllib.request
import zipfile
from pathlib import Path

def _bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


PROJECT = _bundle_root()
LAUNCHER_DIR = PROJECT / "tools" / "launcher"
CFG_PATH = LAUNCHER_DIR / "updater.json"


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
    """Read the local login once, on the main thread, before the window opens."""
    global _token_cache
    token = os.environ.get("FENIX_UPDATE_TOKEN") or _token_cache or ""
    if token:
        _token_cache = token
        return token
    gh = Path(r"C:\Program Files\GitHub CLI\gh.exe")
    if gh.is_file():
        try:
            token = subprocess.check_output(
                [str(gh), "auth", "token"],
                text=True,
                timeout=8,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).strip()
        except Exception:
            token = ""
    if token:
        _token_cache = token
    return token


def _request_headers(download: bool = False) -> dict:
    headers = {
        "User-Agent": "FenixDisplay-Updater",
        "Accept": "application/octet-stream" if download else "application/vnd.github+json",
    }
    token = warm_auth()
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def _fetch_latest_release(owner: str, repo: str) -> dict | None:
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    try:
        req = urllib.request.Request(url, headers=_request_headers())
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass
    gh = Path(r"C:\Program Files\GitHub CLI\gh.exe")
    if not gh.is_file():
        return None
    try:
        raw = subprocess.check_output(
            [str(gh), "api", f"repos/{owner}/{repo}/releases/latest"],
            text=True,
            timeout=20,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        return json.loads(raw)
    except Exception:
        return None


def check_latest(cfg: dict | None = None) -> dict:
    cfg = cfg or load_cfg()
    owner, repo = cfg.get("owner"), cfg.get("repo")
    cur = cfg.get("currentVersion") or "0.0.0"
    if not owner or "YOUR_" in str(owner):
        return {"ok": False, "error": "Update ist noch nicht eingerichtet.", "current": cur}
    data = _fetch_latest_release(str(owner), str(repo))
    if not data:
        return {"ok": False, "error": "Update-Server nicht erreichbar.", "current": cur}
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
        "assetUrl": (asset or {}).get("url") or (asset or {}).get("browser_download_url"),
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


def apply_update(asset_url: str, cfg: dict | None = None, version: str | None = None) -> dict:
    if getattr(sys, "frozen", False):
        return {"ok": False, "error": "Diese Datei wird als Ganzes ersetzt."}
    cfg = cfg or load_cfg()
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
            shutil.copyfileobj(resp, out)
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
        for item in src.iterdir():
            dest = PROJECT / item.name
            if item.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(item, dest)
            else:
                shutil.copy2(item, dest)
        for rel, raw in backups.items():
            p = PROJECT / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
        cfg["currentVersion"] = version or check_latest(cfg).get("latest") or cfg.get("currentVersion")
        CFG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return {"ok": True, "installed": True, "version": cfg["currentVersion"]}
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

"""Download OurAirports CSVs into data/airac/ and build a fast SQLite index."""
from __future__ import annotations

import csv
import sqlite3
import urllib.request
from pathlib import Path

ROOT = Path(r"c:\Users\schmi\Desktop\a320")
AIRAC = ROOT / "data" / "airac"
AIRAC.mkdir(parents=True, exist_ok=True)
DB = AIRAC / "airac.sqlite"

AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
NAVAIDS_URL = "https://davidmegginson.github.io/ourairports-data/navaids.csv"


def download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 100_000:
        print(f"OK cached {dest.name} ({dest.stat().st_size} bytes)")
        return
    print(f"Downloading {url} ...")
    urllib.request.urlretrieve(url, dest)
    print(f"Saved {dest} ({dest.stat().st_size} bytes)")


def build_db() -> None:
    airports_csv = AIRAC / "airports.csv"
    navaids_csv = AIRAC / "navaids.csv"
    download(AIRPORTS_URL, airports_csv)
    download(NAVAIDS_URL, navaids_csv)

    if DB.exists():
        DB.unlink()
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.executescript(
        """
        CREATE TABLE airports (
            icao TEXT PRIMARY KEY,
            name TEXT,
            lat REAL,
            lon REAL,
            elev_ft REAL,
            type TEXT
        );
        CREATE TABLE navaids (
            ident TEXT,
            name TEXT,
            type TEXT,
            lat REAL,
            lon REAL,
            freq REAL
        );
        CREATE INDEX idx_apt_latlon ON airports(lat, lon);
        CREATE INDEX idx_nav_latlon ON navaids(lat, lon);
        CREATE INDEX idx_nav_ident ON navaids(ident);
        """
    )

    apt_rows = []
    with airports_csv.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            icao = (row.get("ident") or "").strip().upper()
            typ = (row.get("type") or "").strip()
            if len(icao) < 3:
                continue
            # Keep useful ND symbols: medium/large airports + some small with ICAO
            if typ not in ("large_airport", "medium_airport", "small_airport"):
                continue
            if typ == "small_airport" and len(icao) != 4:
                continue
            try:
                lat = float(row["latitude_deg"])
                lon = float(row["longitude_deg"])
            except (KeyError, ValueError, TypeError):
                continue
            elev = row.get("elevation_ft") or 0
            try:
                elev_f = float(elev)
            except ValueError:
                elev_f = 0.0
            apt_rows.append((icao, row.get("name") or icao, lat, lon, elev_f, typ))
    cur.executemany("INSERT OR REPLACE INTO airports VALUES (?,?,?,?,?,?)", apt_rows)

    nav_rows = []
    with navaids_csv.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            ident = (row.get("ident") or "").strip().upper()
            typ = (row.get("type") or "").strip().upper()
            if not ident:
                continue
            if typ not in ("VOR", "VORDME", "VORTAC", "TACAN", "NDB", "NDB_DME", "DME"):
                continue
            try:
                lat = float(row["latitude_deg"])
                lon = float(row["longitude_deg"])
            except (KeyError, ValueError, TypeError):
                continue
            freq = row.get("frequency_khz") or 0
            try:
                freq_f = float(freq)
            except ValueError:
                freq_f = 0.0
            nav_rows.append((ident, row.get("name") or ident, typ, lat, lon, freq_f))
    cur.executemany("INSERT INTO navaids VALUES (?,?,?,?,?,?)", nav_rows)
    con.commit()
    con.close()
    print(f"Built {DB}: {len(apt_rows)} airports, {len(nav_rows)} navaids")


if __name__ == "__main__":
    build_db()

"""Eine Datei für den Desktop: Server und Fenix Display."""
import os
import socket
import sys
import threading
import time
from pathlib import Path


def _root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


def _port_open(port: int) -> bool:
    sock = socket.socket()
    sock.settimeout(0.3)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def main() -> None:
    root = _root()
    os.chdir(root)
    sys.path.insert(0, str(root / "tools" / "server"))
    sys.path.insert(0, str(root / "tools" / "launcher"))
    import preview_server

    threading.Thread(target=preview_server.main, name="fenix-server", daemon=True).start()
    for _ in range(80):
        if _port_open(8765):
            break
        time.sleep(0.1)
    import display_launcher
    display_launcher.main()


if __name__ == "__main__":
    main()

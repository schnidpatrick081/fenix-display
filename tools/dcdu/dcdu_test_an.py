"""Zeigt den live DCDU-Stand. Meldungen kommen nur vom offenen VATSIM- oder IVAO-Programm."""
import json
import urllib.request

BASE = "http://127.0.0.1:8765"


def get(path):
    raw = urllib.request.urlopen(BASE + path, timeout=3).read()
    return json.loads(raw.decode("utf-8"))


def main() -> None:
    try:
        body = json.dumps({"on": False}).encode("utf-8")
        req = urllib.request.Request(
            BASE + "/api/dcdu/test",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=3).read()
        clients = get("/api/net/clients")
        dcdu = get("/api/dcdu")
    except Exception as exc:
        print("DCDU nicht erreichbar. Server auf 127.0.0.1:8765 antwortet nicht.")
        print(exc)
        return
    vatsim = bool(clients.get("vatsim"))
    ivao = bool(clients.get("ivao"))
    msgs = dcdu.get("msgs") or []
    print("DCDU live.")
    print("VATSIM Programm: %s" % ("offen" if vatsim else "zu"))
    print("IVAO Programm: %s" % ("offen" if ivao else "zu"))
    print("DCDU Netz: %s" % (clients.get("dcdu") or "keins"))
    print("Meldungen: %d" % len(msgs))
    if not vatsim and not ivao:
        print("Kein Netzprogramm offen. Der Schirm bleibt COM NOT AVAIL.")
    elif not dcdu.get("logged"):
        print("Programm offen. Am DCDU das Rufzeichen und das Hoppie-Logon eintragen, dann kommen die Meldungen.")
    else:
        print("Die Meldungen kommen vom offenen Programm.")


if __name__ == "__main__":
    main()

"""Testmeldungen vom DCDU nehmen."""
import json
import urllib.request

BODY = json.dumps({"on": False}).encode("utf-8")
REQ = urllib.request.Request(
    "http://127.0.0.1:8765/api/dcdu/test",
    data=BODY,
    headers={"Content-Type": "application/json"},
    method="POST",
)

def main() -> None:
    try:
        urllib.request.urlopen(REQ, timeout=3).read()
    except Exception as exc:
        print("DCDU-Test nicht beendet. Server auf 127.0.0.1:8765 antwortet nicht.")
        print(exc)
        return
    print("DCDU-Test aus. Der Schirm zeigt wieder COM NOT AVAIL.")

if __name__ == "__main__":
    main()

"""Put a message on a billboard from the terminal (the operator console does this in Phase 4).

  python approve.py VMS-1 "JAM AHEAD" "USE LC GATE RD"        English only, 5 minutes
  python approve.py VMS-2 "SUBWAY FLOODED" "ROAD CLOSED" --tamil "சுரங்கப்பாதையில் வெள்ளம்" "சாலை மூடப்பட்டது"
  python approve.py VMS-1 --clear                              back to the default helmet message
"""
import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("sign_id", choices=["VMS-1", "VMS-2", "VMS-3"])
ap.add_argument("lines", nargs="*", help="1 to 3 lines, 24 characters each at most")
ap.add_argument("--tamil", nargs="*", default=[], help="the same message in Tamil, shown in turn")
ap.add_argument("--minutes", type=float, default=5)
ap.add_argument("--kind", default="advisory", help="e.g. diversion, closure, caution")
ap.add_argument("--clear", action="store_true")
a = ap.parse_args()
if not a.clear and not 1 <= len(a.lines) <= 3:
    sys.exit("Give 1 to 3 lines, or --clear.")

cfg = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
body = {"sign_id": a.sign_id, "clear": True} if a.clear else {
    "sign_id": a.sign_id, "lines": a.lines, "alt": a.tamil, "kind": a.kind, "ttl_s": int(a.minutes * 60)}
req = urllib.request.Request(cfg["api_url"].rstrip("/") + "/approve", data=json.dumps(body).encode(), method="POST",
                             headers={"content-type": "application/json", "x-operator-key": cfg["operator_key"]})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print(json.dumps(json.loads(r.read()), ensure_ascii=False, indent=2))
except urllib.error.HTTPError as e:
    sys.exit(f"Refused ({e.code}): {e.read().decode(errors='replace')}")

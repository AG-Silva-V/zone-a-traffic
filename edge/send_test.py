"""Play the camera once and check the whole Zone A API. Needs only Python, no installs.

1. Copy config.example.json to config.json and paste your Function URL and both keys.
2. From this folder run:  python send_test.py
"""
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG = Path(__file__).with_name("config.json")
if not CONFIG.exists():
    sys.exit("config.json not found. Copy config.example.json to config.json and fill it in.")
cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
BASE = cfg["api_url"].rstrip("/")
IST = timezone(timedelta(hours=5, minutes=30))


def call(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")}
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach {BASE}: {e.reason}. Check api_url in config.json.")


passed = 0
total = 0


def check(name, ok, detail):
    global passed, total
    total += 1
    passed += bool(ok)
    print(("PASS  " if ok else "FAIL  ") + name)
    if not ok:
        print("      " + json.dumps(detail, ensure_ascii=False)[:400])


cam = {"x-camera-key": cfg["camera_key"]}
op = {"x-operator-key": cfg["operator_key"]}
now = datetime.now(IST).replace(microsecond=0)
window = now - timedelta(seconds=now.second % 30)  # start of the current 30-second window
msg = {"v": 1, "camera_id": "cam-01", "segment_id": "seg-tiruvalam-rd-vit",
       "window_start": window.isoformat(), "window_s": 30, "occupancy": 0.71, "pcu_flow_per_hr": 1930,
       "counts": {"two_wheeler": 9, "car": 4, "auto": 2, "bus_truck": 1}, "median_speed_kmph": 4.2,
       "quality": {"score": 0.88, "brightness": 0.41, "blur": 0.12, "frozen": False, "view_shift_px": 3},
       "hazards": []}

s, b = call("GET", "/health")
check("health answers", s == 200 and b.get("ok"), b)

s, b = call("POST", "/ingest", msg, {"x-camera-key": "wrong"})
check("wrong camera key is refused", s == 401, b)

s, b = call("POST", "/ingest", msg, cam)
check("camera window stored, hint jammed", s == 200 and b.get("ok") and b.get("hint") == "jammed", b)

s, b = call("POST", "/ingest", msg, cam)
check("same window again says duplicate", s == 200 and b.get("duplicate"), b)

s, b = call("POST", "/ingest", {**msg, "occupancy": 3}, cam)
check("bad occupancy is rejected", s == 400, b)

s, b = call("GET", "/state")
seg = next((x for x in b.get("segments", []) if x["segment_id"] == msg["segment_id"]), None)
check("state shows the new window", s == 200 and seg and seg["windows"]
      and seg["windows"][0]["window_start"] == msg["window_start"], b)

s, b = call("POST", "/approve", {"sign_id": "VMS-1", "lines": ["NOPE"]}, {"x-operator-key": "wrong"})
check("wrong operator key is refused", s == 401, b)

s, b = call("POST", "/approve", {"sign_id": "VMS-1", "lines": ["TEST MESSAGE", "FROM PHASE 2"], "kind": "advisory"}, op)
check("operator approves a message for VMS-1", s == 200 and b.get("sign", {}).get("live"), b)

s, b = call("GET", "/sign?id=VMS-1")
check("billboard VMS-1 reads TEST MESSAGE / FROM PHASE 2",
      s == 200 and b.get("sign", {}).get("lines") == ["TEST MESSAGE", "FROM PHASE 2"], b)

print(f"\n{passed} of {total} checks passed")
print("Open " + BASE + "/sign?id=VMS-1 now, and again in 5 minutes: it falls back to the helmet message.")

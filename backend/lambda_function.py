"""Zone A traffic API: one AWS Lambda function behind a Function URL.

Routes
  GET  /health             -> is the API up?
  POST /ingest             -> store one 30-second camera window (header x-camera-key)
  GET  /state              -> last 3 windows + a one-window hint per segment, and all 3 signs
  POST /approve            -> operator puts a message on a sign (header x-operator-key)
  GET  /sign?id=VMS-1      -> what one billboard should show right now

Environment variables (Lambda > Configuration > Environment variables)
  CAMERA_KEY     secret the camera laptop sends; never put it in GitHub
  OPERATOR_KEY   secret the operator console sends; never put it in GitHub
  WINDOWS_TABLE  default zone-a-windows   (partition key segment_id, sort key window_start)
  SIGNS_TABLE    default zone-a-signs     (partition key sign_id)
"""
import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

ddb = boto3.resource("dynamodb")
WINDOWS = ddb.Table(os.environ.get("WINDOWS_TABLE", "zone-a-windows"))
SIGNS = ddb.Table(os.environ.get("SIGNS_TABLE", "zone-a-signs"))
CAMERA_KEY = os.environ.get("CAMERA_KEY", "")
OPERATOR_KEY = os.environ.get("OPERATOR_KEY", "")

# Zone A as drawn in the console: each camera watches one road segment.
SEGMENTS = {
    "seg-tiruvalam-rd-vit": "cam-01",
    "seg-tiruvalam-rd-chittoor": "cam-02",
    "seg-lc-gate-rd": "cam-03",
    "seg-gandhi-nagar-main-rd": "cam-04",
}
SIGN_IDS = ["VMS-1", "VMS-2", "VMS-3"]
DEFAULT_MSG = {"lines": ["WEAR A HELMET", "DRIVE CAREFULLY"],
               "alt": ["தலைக்கவசம் அணியுங்கள்", "கவனமாக ஓட்டுங்கள்"]}

KEEP_WINDOWS_S = 2 * 24 * 3600   # DynamoDB TTL deletes camera windows after 2 days
WINDOWS_PER_SEGMENT = 3          # last 90 seconds per road, enough for the console's state machine
SIGN_TTL_DEFAULT_S = 300         # a sign message expires after 5 minutes unless re-approved
MAX_LINE_CHARS = 24
IST = timezone(timedelta(hours=5, minutes=30))


class BadRequest(Exception):
    pass


# ---------- entry point ----------

def lambda_handler(event, context):
    http = (event.get("requestContext") or {}).get("http") or {}
    method = http.get("method", "GET")
    path = (event.get("rawPath") or "/").rstrip("/") or "/"
    print(method, path)  # shows up in CloudWatch Logs
    try:
        if method == "GET" and path in ("/", "/health"):
            return reply(200, {"ok": True, "time": now_iso()})
        if method == "POST" and path == "/ingest":
            if not CAMERA_KEY or header(event, "x-camera-key") != CAMERA_KEY:
                return reply(401, {"ok": False, "error": "Wrong or missing x-camera-key"})
            return ingest(read_body(event))
        if method == "GET" and path == "/state":
            return state()
        if method == "POST" and path == "/approve":
            return approve(event, read_body(event))
        if method == "GET" and path == "/sign":
            return sign((event.get("queryStringParameters") or {}).get("id"))
        return reply(404, {"ok": False, "error": f"No route for {method} {path}"})
    except BadRequest as e:
        return reply(400, {"ok": False, "error": str(e)})


# ---------- routes ----------

def ingest(m):
    if not isinstance(m, dict):
        raise BadRequest("The message must be one JSON object.")
    errs = []
    if m.get("v") != 1:
        errs.append("v must be 1")
    seg, cam = m.get("segment_id"), m.get("camera_id")
    if seg not in SEGMENTS:
        errs.append("segment_id must be one of " + ", ".join(SEGMENTS))
    elif cam != SEGMENTS[seg]:
        errs.append(f"camera_id for this segment is {SEGMENTS[seg]}")
    ws = parse_time(m.get("window_start"))
    if ws is None:
        errs.append("window_start must look like 2026-11-30T18:00:00+05:30")
    if not is_num(m.get("occupancy")) or not 0 <= m["occupancy"] <= 1:
        errs.append("occupancy must be a number from 0 to 1")
    if not is_num(m.get("median_speed_kmph")) or m["median_speed_kmph"] < 0:
        errs.append("median_speed_kmph must be 0 or more")
    q = m.get("quality")
    if not isinstance(q, dict) or not is_num(q.get("score")):
        errs.append("quality.score is missing")
    if errs:
        raise BadRequest(". ".join(errs) + ".")
    now = int(time.time())
    if ws > now + 60:
        raise BadRequest("Dropped: this window has not started yet. Check the camera laptop's clock.")

    item = dict(m)
    item["received_at"] = now
    item["expires_at"] = now + KEEP_WINDOWS_S
    try:
        # Store each window once: a second copy of the same segment + window is ignored.
        WINDOWS.put_item(Item=item, ConditionExpression="attribute_not_exists(window_start)")
    except ddb.meta.client.exceptions.ConditionalCheckFailedException:
        print("duplicate", seg, m["window_start"])
        return reply(200, {"ok": True, "duplicate": True, "note": "Already stored for this window; ignored."})
    print("stored", seg, m["window_start"])
    return reply(200, {"ok": True, "stored": True, "segment_id": seg, "window_start": m["window_start"],
                       "hint": hint(m)})


def state():
    segments = []
    for seg, cam in SEGMENTS.items():
        r = WINDOWS.query(KeyConditionExpression=Key("segment_id").eq(seg),
                          ScanIndexForward=False, Limit=WINDOWS_PER_SEGMENT)
        windows = [{k: v for k, v in w.items() if k != "expires_at"} for w in r.get("Items", [])]
        segments.append({"segment_id": seg, "camera_id": cam, "windows": windows,
                         "hint": hint(windows[0]) if windows else "unknown"})
    signs = {i["sign_id"]: i for i in scan_all(SIGNS)}
    return reply(200, {"ok": True, "time": now_iso(), "segments": segments,
                       "signs": [sign_view(signs.get(sid), sid) for sid in SIGN_IDS]})


def approve(event, m):
    if not OPERATOR_KEY or header(event, "x-operator-key") != OPERATOR_KEY:
        return reply(401, {"ok": False, "error": "Wrong or missing operator key."})
    if not isinstance(m, dict):
        raise BadRequest("The body must be one JSON object.")
    sid = m.get("sign_id")
    if sid not in SIGN_IDS:
        raise BadRequest("sign_id must be one of " + ", ".join(SIGN_IDS))
    now = int(time.time())

    if m.get("clear"):
        lines, alt, kind, expires = [], [], "cleared", now
    else:
        lines, alt = m.get("lines"), m.get("alt") or []
        if not isinstance(lines, list) or not 1 <= len(lines) <= 3 or not all(isinstance(x, str) and x.strip() for x in lines):
            raise BadRequest("lines must be a list of 1 to 3 non-empty strings.")
        if any(len(x) > MAX_LINE_CHARS for x in lines):
            raise BadRequest(f"Each line must be {MAX_LINE_CHARS} characters or fewer.")
        if not isinstance(alt, list) or not all(isinstance(x, str) for x in alt):
            raise BadRequest("alt must be a list of strings (the Tamil lines).")
        kind = str(m.get("kind") or "advisory")
        ttl = m.get("ttl_s", SIGN_TTL_DEFAULT_S)
        ttl = int(ttl) if is_num(ttl) else SIGN_TTL_DEFAULT_S
        expires = now + max(30, min(ttl, 900))

    r = SIGNS.update_item(
        Key={"sign_id": sid},
        UpdateExpression="SET #ln = :ln, #alt = :alt, #kind = :kind, #pub = :now, #exp = :exp ADD #seq :one",
        ExpressionAttributeNames={"#ln": "lines", "#alt": "alt", "#kind": "kind", "#pub": "published_at",
                                  "#exp": "expires_s", "#seq": "seq"},
        ExpressionAttributeValues={":ln": [x.strip().upper() for x in lines],
                                   ":alt": alt, ":kind": kind, ":now": now, ":exp": expires, ":one": 1},
        ReturnValues="ALL_NEW",
    )
    print("sign", sid, "seq", r["Attributes"]["seq"], lines)
    return reply(200, {"ok": True, "sign": sign_view(r["Attributes"], sid)})


def sign(sid):
    if sid not in SIGN_IDS:
        raise BadRequest("Add ?id= with one of " + ", ".join(SIGN_IDS) + ", e.g. /sign?id=VMS-1")
    item = SIGNS.get_item(Key={"sign_id": sid}).get("Item")
    return reply(200, {"ok": True, "time": now_iso(), "sign": sign_view(item, sid)})


# ---------- helpers ----------

def sign_view(item, sid):
    """An expired or never-set sign shows the default safety message (live = False)."""
    item = item or {}
    if item.get("expires_s", 0) > time.time():
        return {"sign_id": sid, "live": True, "seq": item.get("seq", 0),
                **{k: item.get(k) for k in ("lines", "alt", "kind", "published_at", "expires_s")}}
    return {"sign_id": sid, "live": False, "seq": item.get("seq", 0), "kind": "default", **DEFAULT_MSG}


def hint(w):
    """One-window guess, same thresholds as the console. The console's state machine has the final say."""
    q = w.get("quality") or {}
    if q.get("frozen") or q.get("score", 0) < Decimal("0.5"):
        return "unknown"
    o, v = w["occupancy"], w["median_speed_kmph"]
    if o >= Decimal("0.6") and v < 8:
        return "jammed"
    return "slow" if o >= Decimal("0.35") else "free"


def header(event, name):
    return (event.get("headers") or {}).get(name, "")


def read_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        return json.loads(raw, parse_float=Decimal)  # DynamoDB needs Decimal, not float
    except ValueError:
        raise BadRequest("The body is not valid JSON.")


def parse_time(s):
    """Accept ISO time in IST, e.g. 2026-11-30T18:00:30+05:30. Returns Unix seconds or None."""
    if not isinstance(s, str) or not s.endswith("+05:30"):
        return None
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


def is_num(x):
    return isinstance(x, (int, Decimal)) and not isinstance(x, bool)


def scan_all(table):
    out, kw = [], {}
    while True:
        r = table.scan(**kw)
        out += r.get("Items", [])
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def now_iso():
    return datetime.now(IST).isoformat(timespec="seconds")


def to_json(x):
    if isinstance(x, Decimal):
        return int(x) if x == x.to_integral_value() else float(x)
    raise TypeError(f"Cannot send {type(x).__name__} as JSON")


def reply(status, body):
    # No CORS headers here: the Function URL's CORS settings add them.
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=to_json, ensure_ascii=False)}

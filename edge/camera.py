"""Zone A roadside camera: count vehicles with YOLO and send one message every 30 seconds.

Video never leaves this laptop. Only the numbers in the team's message contract go to AWS.

Run (from the edge folder, with the virtual environment active):
  python camera.py                 live camera or video file from config.json, shows a preview window
  python camera.py --no-window     same, without the preview
  python camera.py --fake jam      no camera: send made-up windows (jam, slow, free, block, frozen)
  python camera.py --fake jam --once   send a single made-up window and stop

config.json keys used here (see config.example.json):
  api_url, camera_key                 from Phase 2
  camera_id, segment_id               which camera and road this laptop plays, e.g. cam-01 / seg-tiruvalam-rd-vit
  source                              0 for the built-in webcam, 1 for a USB/phone camera, or a video file path
  roi                                 [left, top, right, bottom] as fractions of the frame: the patch of road to watch
  metres_across_roi                   real road length across the ROI width, for speed (estimate it on Google Maps)
  free_speed_kmph                     normal speed on this road, used when no vehicle can be tracked
"""
import argparse
import json
import math
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

WIN = 30                       # seconds per window, fixed by the contract
DETECT_EVERY_S = 0.4           # run YOLO about 2.5 times a second; plenty for traffic, light on a laptop
STILL_PX = 6                   # a vehicle moving less than this many pixels per second counts as stopped
IST = timezone(timedelta(hours=5, minutes=30))

# COCO class names that YOLO knows -> the contract's vehicle groups. YOLO has no "auto rickshaw" class:
# autos usually come out as car or motorcycle, so the auto count stays 0 unless you train a custom model.
GROUP = {"motorcycle": "two_wheeler", "bicycle": "two_wheeler", "car": "car", "bus": "bus_truck", "truck": "bus_truck"}
# Passenger-car units per vehicle group. Approximate values; change them if your guide or professor gives others.
PCU = {"two_wheeler": 0.5, "car": 1.0, "auto": 1.2, "bus_truck": 3.0}


def load_config():
    path = Path(__file__).with_name("config.json")
    if not path.exists():
        sys.exit("config.json not found. Copy config.example.json to config.json and fill it in.")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("camera_id", "cam-01")
    cfg.setdefault("segment_id", "seg-tiruvalam-rd-vit")
    cfg.setdefault("source", 0)
    cfg.setdefault("roi", [0.0, 0.35, 1.0, 1.0])
    cfg.setdefault("metres_across_roi", 25)
    cfg.setdefault("free_speed_kmph", 35)
    return cfg


# ---------- sending ----------

def send(cfg, msg):
    req = urllib.request.Request(cfg["api_url"].rstrip("/") + "/ingest", data=json.dumps(msg).encode(),
                                 method="POST", headers={"content-type": "application/json",
                                                         "x-camera-key": cfg["camera_key"]})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = {"ok": False, "status": e.code, "error": e.read().decode(errors="replace")[:300]}
    except urllib.error.URLError as e:
        body = {"ok": False, "error": f"network: {e.reason}"}  # keep running; the next window tries again
    t = msg["window_start"][11:19]
    print(f"{t}  occ {msg['occupancy']:.2f}  speed {msg['median_speed_kmph']:>5} km/h  "
          f"pcu/h {msg['pcu_flow_per_hr']:>5}  q {msg['quality']['score']:.2f}  "
          f"hazards {len(msg['hazards'])}  ->  {body.get('hint') or body.get('note') or body.get('error') or body}")
    return body


def window_start_of(ts):
    return int(ts // WIN * WIN)


def iso(ts):
    return datetime.fromtimestamp(ts, IST).isoformat(timespec="seconds")


# ---------- one 30-second window ----------

class Window:
    """Collects detections for one 30-second window and turns them into one contract message."""

    def __init__(self, start):
        self.start = start
        self.occ = []                  # fraction of the ROI covered by vehicles, per sampled frame
        self.tracks = {}               # track id -> vehicle group, for unique counts
        self.untracked_peak = {}       # if tracking isn't available: most vehicles seen at once, per group
        self.speeds = []               # km/h, one per moving track step
        self.bright, self.blur, self.diffs = [], [], []

    def add(self, occ, dets, speeds, bright, blur, diff):
        self.occ.append(occ)
        seen = {}
        for tid, group, _box in dets:
            if tid is not None:
                self.tracks[tid] = group
            seen[group] = seen.get(group, 0) + 1
        for g, n in seen.items():
            self.untracked_peak[g] = max(self.untracked_peak.get(g, 0), n)
        self.speeds += speeds
        self.bright.append(bright)
        self.blur.append(blur)
        if diff is not None:
            self.diffs.append(diff)

    def message(self, cfg, hazards):
        counts = {"two_wheeler": 0, "car": 0, "auto": 0, "bus_truck": 0}
        if self.tracks:
            for g in self.tracks.values():
                counts[g] += 1
        else:
            counts.update(self.untracked_peak)
        occ = statistics.fmean(self.occ) if self.occ else 0.0
        pcu = sum(counts[g] * PCU[g] for g in counts) * 3600 / WIN
        if self.speeds:
            speed = statistics.median(self.speeds)
        else:
            # No vehicle could be tracked: estimate from how full the road is (same curve as the console's simulator).
            speed = cfg["free_speed_kmph"] * (1 - min(occ, 0.98)) ** 1.6
        bright = statistics.fmean(self.bright) if self.bright else 0.0
        blur = statistics.fmean(self.blur) if self.blur else 1.0
        frozen = len(self.diffs) >= 5 and max(self.diffs) < 0.05   # identical frames: the feed is stuck
        score = 0.0 if frozen or not self.occ else round(
            max(0.0, min(1.0, 1.0 - max(0.0, 0.18 - bright) * 4 - max(0.0, blur - 0.6))), 2)
        return {
            "v": 1, "camera_id": cfg["camera_id"], "segment_id": cfg["segment_id"],
            "window_start": iso(self.start), "window_s": WIN,
            "occupancy": round(occ, 2), "pcu_flow_per_hr": int(round(pcu)), "counts": counts,
            "median_speed_kmph": round(max(0.0, speed), 1),
            "quality": {"score": score, "brightness": round(bright, 2), "blur": round(blur, 2),
                        "frozen": frozen, "view_shift_px": 0},
            "hazards": hazards,
        }


# ---------- measuring one frame ----------

def roi_px(cfg, w, h):
    l, t, r, b = cfg["roi"]
    return int(l * w), int(t * h), int(r * w), int(b * h)


def measure(np, cv2, frame, prev_gray, roi, dets):
    """Occupancy of the ROI, image brightness, blur and change from the previous frame."""
    x1, y1, x2, y2 = roi
    mask = np.zeros((y2 - y1, x2 - x1), dtype=bool)
    for _tid, _g, (bx1, by1, bx2, by2) in dets:
        cx1, cy1 = max(int(bx1), x1) - x1, max(int(by1), y1) - y1
        cx2, cy2 = min(int(bx2), x2) - x1, min(int(by2), y2) - y1
        if cx2 > cx1 and cy2 > cy1:
            mask[cy1:cy2, cx1:cx2] = True
    occ = float(mask.mean()) if mask.size else 0.0
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    patch = gray[y1:y2, x1:x2]
    bright = float(patch.mean()) / 255 if patch.size else 0.0
    sharp = float(cv2.Laplacian(patch, cv2.CV_64F).var()) if patch.size else 0.0
    blur = max(0.0, min(1.0, 1.0 - sharp / 300))     # 0 = sharp, 1 = very blurry
    diff = float(cv2.absdiff(gray, prev_gray).mean()) if prev_gray is not None else None
    return occ, bright, blur, diff, gray


class Tracks:
    """Remembers where each tracked vehicle was, to work out speed and spot stopped objects."""

    def __init__(self):
        self.last = {}        # tid -> (t, cx, cy)
        self.still_since = {} # tid -> time it stopped moving

    def update(self, t, dets, m_per_px):
        speeds, alive = [], set()
        for tid, _g, (x1, y1, x2, y2) in dets:
            if tid is None:
                continue
            alive.add(tid)
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            if tid in self.last:
                t0, px, py = self.last[tid]
                dt = t - t0
                if dt > 0:
                    px_s = math.hypot(cx - px, cy - py) / dt
                    speeds.append(px_s * m_per_px * 3.6)
                    if px_s < STILL_PX:
                        self.still_since.setdefault(tid, t0)
                    else:
                        self.still_since.pop(tid, None)
            self.last[tid] = (t, cx, cy)
        for tid in list(self.last):
            if tid not in alive and t - self.last[tid][0] > 5:   # gone for 5 s: forget it
                self.last.pop(tid, None)
                self.still_since.pop(tid, None)
        return speeds

    def hazards(self, t):
        """A vehicle stopped for 60 s or more is reported. The console flags a blockage at 120 s with low flow."""
        out = []
        for tid, since in self.still_since.items():
            age = t - since
            if age >= 60:
                out.append({"type": "stationary_object", "confidence": 0.8, "age_s": int(age)})
        return sorted(out, key=lambda h: -h["age_s"])[:1]


# ---------- YOLO ----------

class Yolo:
    def __init__(self):
        try:
            from ultralytics import YOLO
        except ImportError:
            sys.exit("ultralytics is not installed. Activate the virtual environment, then: pip install ultralytics")
        self.model = YOLO("yolov8n.pt")   # downloads about 6 MB the first time
        self.track_ok = True

    def __call__(self, frame):
        """Returns [(track_id or None, group, (x1, y1, x2, y2)), ...] for vehicles only."""
        if self.track_ok:
            try:
                r = self.model.track(frame, persist=True, verbose=False, conf=0.3)[0]
            except Exception as e:  # tracker extras missing: carry on with plain detection
                print("Tracking unavailable, counting without it:", e)
                self.track_ok = False
                r = self.model(frame, verbose=False, conf=0.3)[0]
        else:
            r = self.model(frame, verbose=False, conf=0.3)[0]
        names, out = r.names, []
        ids = r.boxes.id.tolist() if r.boxes.id is not None else [None] * len(r.boxes)
        for box, cls, tid in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist(), ids):
            g = GROUP.get(names[int(cls)])
            if g:
                out.append((int(tid) if tid is not None else None, g, tuple(box)))
        return out


def run_camera(cfg, show):
    import cv2
    import numpy as np
    detect = Yolo()
    src = cfg["source"]
    cap = cv2.VideoCapture(int(src) if str(src).isdigit() else src)
    if not cap.isOpened():
        sys.exit(f"Could not open video source {src!r}. On a Mac, allow Terminal in "
                 "System Settings > Privacy & Security > Camera, then try again.")
    is_file = not str(src).isdigit()
    tracks, prev_gray = Tracks(), None
    win = Window(window_start_of(time.time()))
    last_detect = 0.0
    print(f"Watching {src!r} as {cfg['camera_id']} on {cfg['segment_id']}. A line prints every {WIN} s. Ctrl+C stops.")
    while True:
        ok, frame = cap.read()
        if not ok:
            if is_file:                       # loop a recorded video forever
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                continue
            print("Camera stopped giving frames; retrying in 2 s")
            time.sleep(2)
            continue
        now = time.time()
        ws = window_start_of(now)
        if ws != win.start:                   # window finished: send it, start the next
            send(cfg, win.message(cfg, tracks.hazards(now)))
            win = Window(ws)
        if now - last_detect >= DETECT_EVERY_S:
            last_detect = now
            h, w = frame.shape[:2]
            roi = roi_px(cfg, w, h)
            dets = [d for d in detect(frame) if inside(d[2], roi)]
            m_per_px = cfg["metres_across_roi"] / max(1, roi[2] - roi[0])
            speeds = tracks.update(now, dets, m_per_px)
            occ, bright, blur, diff, prev_gray = measure(np, cv2, frame, prev_gray, roi, dets)
            win.add(occ, dets, speeds, bright, blur, diff)
            if show:
                draw(cv2, frame, roi, dets, occ, ws + WIN - now)
        if show:
            cv2.imshow("Zone A camera (q to quit)", frame)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
        elif is_file:
            time.sleep(1 / 30)                # play files at roughly real speed
    cap.release()


def inside(box, roi):
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return roi[0] <= cx <= roi[2] and roi[1] <= cy <= roi[3]


def draw(cv2, frame, roi, dets, occ, left):
    cv2.rectangle(frame, roi[:2], roi[2:], (0, 196, 246), 2)
    for tid, g, (x1, y1, x2, y2) in dets:
        cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), (60, 200, 60), 2)
        cv2.putText(frame, f"{g} {tid if tid is not None else ''}", (int(x1), int(y1) - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 200, 60), 1)
    cv2.putText(frame, f"occupancy {occ:.2f}   next send in {left:4.0f} s", (12, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 196, 246), 2)


# ---------- made-up windows, for demos and when the camera fails ----------

FAKE = {   # occupancy, speed km/h, pcu/h, quality score, frozen, stationary object age
    "free":   (0.15, 32, 600, 0.9, False, None),
    "slow":   (0.45, 15, 1700, 0.88, False, None),
    "jam":    (0.75, 4, 1900, 0.88, False, None),
    "block":  (0.35, 1, 120, 0.85, False, 150),
    "frozen": (0.0, 0, 0, 0.0, True, None),
}


def run_fake(cfg, scenario, once):
    occ, spd, pcu, score, frozen, obj = FAKE[scenario]
    print(f"Sending made-up '{scenario}' windows as {cfg['camera_id']} on {cfg['segment_id']}. Ctrl+C stops.")
    while True:
        ws = window_start_of(time.time())
        veh = pcu / 0.9225 * WIN / 3600
        msg = {"v": 1, "camera_id": cfg["camera_id"], "segment_id": cfg["segment_id"], "window_start": iso(ws),
               "window_s": WIN, "occupancy": occ, "pcu_flow_per_hr": pcu,
               "counts": {"two_wheeler": round(veh * .55), "car": round(veh * .25), "auto": round(veh * .15),
                          "bus_truck": round(veh * .05)},
               "median_speed_kmph": spd,
               "quality": {"score": score, "brightness": 0.4, "blur": 0.1, "frozen": frozen, "view_shift_px": 0},
               "hazards": [{"type": "stationary_object", "confidence": 0.85, "age_s": obj}] if obj else []}
        send(cfg, msg)
        if once:
            return
        time.sleep(ws + WIN + 1 - time.time())   # wait for the next window


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fake", choices=sorted(FAKE), help="send made-up windows instead of using a camera")
    ap.add_argument("--once", action="store_true", help="with --fake: send one window and stop")
    ap.add_argument("--no-window", action="store_true", help="don't open the preview window")
    a = ap.parse_args()
    config = load_config()
    try:
        if a.fake:
            run_fake(config, a.fake, a.once)
        else:
            run_camera(config, not a.no_window)
    except KeyboardInterrupt:
        print("\nStopped.")

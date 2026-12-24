"""
Stage 2a: mark the meter once per camera session.

    python3 stage2_mark.py ~/lamont/results                 # mark every session that is not marked yet
    python3 stage2_mark.py ~/lamont/results --list          # show sessions and their reference clips, no window
    python3 stage2_mark.py ~/lamont/results --redo CH4IMNY_Camera/2     # redo one session
    python3 stage2_mark.py ~/lamont/results --review        # rebuild the check images only

Reads the Stage 1 outputs (results/<camera>/sessions.csv and clips.csv). For each session it picks a
clean daytime clip from the middle of the session, saves one full resolution frame as the reference
image, and asks you to mark the meter on it. Marks are saved after every session, so you can quit
(Q) at any time and continue later.

For each session after the first, it first tries to carry the previous session's marks over
automatically (feature matching). If the overlay looks right, press ENTER and you are done with that
session. Otherwise press D (dial meter) or C (counter meter) to mark by hand, or X to skip the session.

Marking a DIAL meter, for each camera view (top, then bottom):
    1. click on the meter (zooms in)
    2. click the centre of each dial, in this order: top row left to right, then bottom row left to right
    3. click on the edge (rim) of the first dial (sets the dial size)
    4. click the top left corner, then the top right corner, of the white meter face (sets "up")
Marking a COUNTER meter, for each view and each wheel window listed in meters.json:
    click the 4 corners of the row of wheels: top left, top right, bottom right, bottom left

Keys:  ENTER accept   BACKSPACE undo last click   R restart this view   N meter not usable in this view
       D dial meter   C counter meter   X skip session   Q save and quit

Outputs in results/stage2/:
    marks.json                    all marks (the input for Stage 2b alignment and Stage 3 reading)
    refs/<camera>_s<N>.jpg        the reference frame of each session
    refs/<camera>_s<N>_marked.jpg the same frame with the marks drawn, for checking
    review.jpg                    all marked sessions side by side

Requires: ffmpeg on PATH, pip install opencv-python numpy
"""
import argparse
import csv
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clipsource as CS  # noqa: E402

HERE = Path(__file__).resolve().parent
VIEW_H = 1296                  # each camera view is 2304 x 1296; the file stacks top over bottom
SCREEN_H = 860                 # height of the overview window
ZOOM_HALF = 260                # zoom window shows a 520 x 520 pixel area ...
ZOOM_SCALE = 1.6               # ... enlarged 1.6 times
KEY_ENTER = (13, 10, 3)
KEY_BACK = (8, 127)


# ---------------------------------------------------------------- data loading

def read_csv(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def load_sessions(results):
    out = []
    for cam_dir in sorted(p for p in results.iterdir() if (p / "sessions.csv").exists()):
        clips = read_csv(cam_dir / "clips.csv")
        for s in read_csv(cam_dir / "sessions.csv"):
            members = [c for c in clips if s["start"] <= c["start_local"] <= s["last_clip_start"]]
            out.append({"key": f"{cam_dir.name}/{s['session']}", "camera": cam_dir.name,
                        "session": int(s["session"]), "start": s["start"], "end": s["last_clip_start"],
                        "clips": members})
    return out


def pick_reference_clip(clips):
    """Clean clip, in daylight if possible, closest to the middle of the session."""
    def usable(c):
        return c.get("keyframes") not in ("", "0", None) and c.get("width") not in ("", None)
    clean = [c for c in clips if usable(c) and not c.get("flags")]
    pool = clean or [c for c in clips if usable(c)]
    if not pool:
        return None
    hour = lambda c: int(c["start_local"][11:13])
    pool = [c for c in pool if 10 <= hour(c) < 16] or [c for c in pool if 7 <= hour(c) < 19] or pool
    mid = clips[len(clips) // 2]["start_local"]
    return min(pool, key=lambda c: abs(datetime.fromisoformat(c["start_local"]) -
                                       datetime.fromisoformat(mid)).total_seconds())


def extract_frame(clip_path, dest):
    for t in ("30", "10", "1", "0"):
        Path(dest).unlink(missing_ok=True)
        with CS.ffmpeg_input(clip_path) as inp:
            subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-ss", t, "-i", inp, "-frames:v", "1",
                            "-q:v", "2", str(dest)], capture_output=True, timeout=120)
        img = cv2.imread(str(dest)) if Path(dest).exists() else None
        if img is not None:
            return img
    return None


def split(img):
    return {"top": img[:VIEW_H], "bottom": img[VIEW_H:2 * VIEW_H]}


# ---------------------------------------------------------------- geometry helpers

def finish_dial_view(centres, rim, edge_left, edge_right):
    centres = np.array(centres, float)
    radius = float(np.linalg.norm(np.array(rim) - centres[0]))
    h = np.array(edge_right, float) - np.array(edge_left, float)
    h /= np.linalg.norm(h) + 1e-9
    up = np.array([h[1], -h[0]])            # image y points down, so this is "up" on the meter face
    return {"dials": [{"id": f"d{i + 1}", "center": [round(x, 1), round(y, 1)]} for i, (x, y) in enumerate(centres)],
            "radius": round(radius, 1), "up": [round(float(up[0]), 4), round(float(up[1]), 4)],
            "face_top_edge": [list(map(float, edge_left)), list(map(float, edge_right))]}


def view_points(v):
    """All marked points of one view, for transfer between sessions."""
    if "dials" in v:
        pts = [d["center"] for d in v["dials"]] + v["face_top_edge"]
    else:
        pts = [p for w in v["windows"] for p in w["corners"]]
    return np.array(pts, np.float32)


def apply_points(v, pts, scale):
    v = json.loads(json.dumps(v))
    if "dials" in v:
        n = len(v["dials"])
        for i, d in enumerate(v["dials"]):
            d["center"] = [round(float(pts[i][0]), 1), round(float(pts[i][1]), 1)]
        v["face_top_edge"] = [pts[n].tolist(), pts[n + 1].tolist()]
        v["radius"] = round(v["radius"] * scale, 1)
        h = pts[n + 1] - pts[n]
        h = h / (np.linalg.norm(h) + 1e-9)
        v["up"] = [round(float(h[1]), 4), round(float(-h[0]), 4)]
    else:
        k = 0
        for w in v["windows"]:
            w["corners"] = [[round(float(x), 1), round(float(y), 1)] for x, y in pts[k:k + 4]]
            k += 4
    return v


_SIFT = None


def _edges(g):
    g = cv2.createCLAHE(2.0, (8, 8)).apply(g)
    g = cv2.GaussianBlur(g, (3, 3), 0)
    m = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))
    return m / (m.max() + 1e-6)


def _sift_transform(g1, mask, g2):
    global _SIFT
    _SIFT = _SIFT or cv2.SIFT_create(nfeatures=4000)
    k1, d1 = _SIFT.detectAndCompute(g1, mask)
    k2, d2 = _SIFT.detectAndCompute(g2, None)
    if d1 is None or d2 is None or len(k1) < 10 or len(k2) < 10:
        return None, 0
    good = [m[0] for m in cv2.BFMatcher().knnMatch(d1, d2, k=2)
            if len(m) == 2 and m[0].distance < 0.75 * m[1].distance]
    if len(good) < 12:
        return None, len(good)
    a = np.float32([k1[m.queryIdx].pt for m in good])
    b = np.float32([k2[m.trainIdx].pt for m in good])
    M, inl = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC, ransacReprojThreshold=4.0)
    n_in = int(inl.sum()) if inl is not None else 0
    return (M if n_in >= 15 else None), n_in


def _template_transform(g1, box, g2, ds=0.5):
    """Find the meter face (edge image) in the new frame over scales 0.75 to 1.3 and rotations of
    +/- 8 degrees, then refine with ECC. Robust to lighting changes and a low texture meter face."""
    x0, y0, x1, y1 = box
    E1 = _edges(cv2.resize(g1, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA))
    E2 = _edges(cv2.resize(g2, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA))
    tx0, ty0, tx1, ty1 = [int(v * ds) for v in box]
    tpl = E1[ty0:ty1, tx0:tx1]
    best = (-1.0, None)
    for sc in np.arange(0.75, 1.34, 0.04):
        for rot in range(-8, 9, 2):
            M = cv2.getRotationMatrix2D((tpl.shape[1] / 2, tpl.shape[0] / 2), rot, sc)
            w, h = int(tpl.shape[1] * sc * 1.15), int(tpl.shape[0] * sc * 1.15)
            M[:, 2] += [(w - tpl.shape[1]) / 2, (h - tpl.shape[0]) / 2]
            t = cv2.warpAffine(tpl, M, (w, h))
            if t.shape[0] >= E2.shape[0] or t.shape[1] >= E2.shape[1]:
                continue
            _, mx, _, loc = cv2.minMaxLoc(cv2.matchTemplate(E2, t, cv2.TM_CCOEFF_NORMED))
            if mx > best[0]:
                best = (mx, (sc, rot, loc, w, h))
    score, (sc, rot, loc, w, h) = best
    oldc = np.array([(x0 + x1) / 2, (y0 + y1) / 2])
    newc = np.array([loc[0] + w / 2, loc[1] + h / 2]) / ds
    th = np.deg2rad(rot)
    R = sc * np.array([[np.cos(th), np.sin(th)], [-np.sin(th), np.cos(th)]])
    M = np.hstack([R, (newc - R @ oldc)[:, None]]).astype(np.float32)
    try:
        mask = np.zeros(g1.shape, np.uint8)
        mask[y0:y1, x0:x1] = 255
        _, M = cv2.findTransformECC(_edges(g1), _edges(g2), M, cv2.MOTION_AFFINE,
                                    (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 100, 1e-5), mask, 5)
    except cv2.error:
        pass
    return M, float(score)


def transfer(prev_img, prev_view, new_img, margin=250):
    """Carry marks from one reference image to another (same camera view).
    Tries SIFT feature matching first, then edge template matching. Returns (marks or None, description)."""
    pts = view_points(prev_view)
    g1 = cv2.cvtColor(prev_img, cv2.COLOR_BGR2GRAY)
    g2 = cv2.cvtColor(new_img, cv2.COLOR_BGR2GRAY)
    x0, y0 = np.maximum(pts.min(0) - margin, 0).astype(int)
    x1, y1 = (pts.max(0) + margin).astype(int)
    mask = np.zeros(g1.shape, np.uint8)
    mask[y0:y1, x0:x1] = 255
    M, n_in = _sift_transform(g1, mask, g2)
    how = f"{n_in} feature matches"
    if M is None:
        pad = 40
        box = (*np.maximum(pts.min(0) - pad, 0).astype(int), *(pts.max(0) + pad).astype(int))
        M, score = _template_transform(g1, box, g2)
        how = f"template match {score:.2f}"
        if score < 0.2:
            return None, how + " (too weak)"
    scale = float(np.sqrt(abs(np.linalg.det(M[:, :2]))))
    new_pts = cv2.transform(pts.reshape(-1, 1, 2), M).reshape(-1, 2)
    return apply_points(prev_view, new_pts, scale), how


# ---------------------------------------------------------------- drawing

def draw_view(img, v, scale=1.0, offset=(0, 0), thick=2):
    ox, oy = offset
    P = lambda p: (int((p[0] - ox) * scale), int((p[1] - oy) * scale))
    if not v:
        return img
    if "dials" in v:
        r = v["radius"] * scale
        up = np.array(v["up"])
        for d in v["dials"]:
            c = np.array(d["center"])
            cv2.circle(img, P(c), max(int(r), 2), (0, 0, 255), thick)
            cv2.line(img, P(c), P(c + up * v["radius"] * 1.25), (0, 255, 255), thick)
            cv2.putText(img, d["id"], P(c + np.array([-v["radius"], -v["radius"] * 1.15])),
                        cv2.FONT_HERSHEY_SIMPLEX, max(0.4, 0.5 * scale * 1.6), (0, 0, 255), thick)
    else:
        for w in v["windows"]:
            poly = np.array([P(p) for p in w["corners"]], np.int32)
            cv2.polylines(img, [poly], True, (0, 0, 255), thick)
            tl, tr, br, bl = [np.array(p, float) for p in w["corners"]]
            n = w["wheels"]
            for i in range(1, n):
                f = i / n
                cv2.line(img, P(tl + (tr - tl) * f), P(bl + (br - bl) * f), (0, 255, 255), 1)
            cv2.putText(img, w["name"], P(tl + np.array([0, -8])), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, (0, 0, 255), thick)
    return img


def marked_image(img, entry):
    out = img.copy()
    for name, part in split(out).items():
        v = (entry.get("views") or {}).get(name)
        if v:
            draw_view(part, v, thick=3)
    label = f"{entry['key']}  {entry.get('meter', '')}  {entry.get('method', '')}  ref {entry.get('ref_time', '')[:16]}"
    cv2.putText(out, label, (20, 60), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 255), 4)
    return out


def banner(img, lines):
    h = 26 * len(lines) + 12
    cv2.rectangle(img, (0, 0), (img.shape[1], h), (0, 0, 0), -1)
    for i, t in enumerate(lines):
        cv2.putText(img, t, (10, 24 + 26 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
    return img


# ---------------------------------------------------------------- interactive marking

class Clicks:
    def __init__(self):
        self.pts = []

    def cb(self, event, x, y, flags, param):
        if event == cv2.EVENT_LBUTTONDOWN:
            self.pts.append((x, y))


WIN = "gas meter marking"


def wait_key():
    k = cv2.waitKey(30)
    return -1 if k < 0 else k & 0xFF


def show(img):
    cv2.imshow(WIN, img)


def ask_overview(img, lines, allow_click=False):
    """Show the full stacked frame. Returns ('key', k) or ('click', (view, x, y) in view coordinates)."""
    s = SCREEN_H / img.shape[0]
    small = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    clicks = Clicks()
    cv2.setMouseCallback(WIN, clicks.cb)
    show(banner(small.copy(), lines))
    while True:
        k = wait_key()
        if k != -1:
            return "key", k
        if allow_click and clicks.pts:
            x, y = clicks.pts[-1]
            fx, fy = x / s, y / s
            view = "top" if fy < VIEW_H else "bottom"
            return "click", (view, fx, fy - (VIEW_H if view == "bottom" else 0))


def zoom_clicks(view_img, centre, prompts, guide=None):
    """Zoomed window around centre; collect one click per prompt. Returns list of points (view coords),
    or 'restart' / 'notusable' / 'quit'."""
    cx, cy = int(centre[0]), int(centre[1])
    x0 = int(np.clip(cx - ZOOM_HALF, 0, view_img.shape[1] - 2 * ZOOM_HALF))
    y0 = int(np.clip(cy - ZOOM_HALF, 0, view_img.shape[0] - 2 * ZOOM_HALF))
    crop = view_img[y0:y0 + 2 * ZOOM_HALF, x0:x0 + 2 * ZOOM_HALF]
    base = cv2.resize(crop, None, fx=ZOOM_SCALE, fy=ZOOM_SCALE, interpolation=cv2.INTER_CUBIC)
    clicks = Clicks()
    cv2.setMouseCallback(WIN, clicks.cb)
    while True:
        pts = [(x / ZOOM_SCALE + x0, y / ZOOM_SCALE + y0) for x, y in clicks.pts]
        img = base.copy()
        for i, (x, y) in enumerate(clicks.pts):
            cv2.drawMarker(img, (x, y), (0, 0, 255), cv2.MARKER_CROSS, 18, 2)
            cv2.putText(img, str(i + 1), (x + 6, y - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
        if guide is not None:
            gh = 220
            g = cv2.resize(guide, (int(guide.shape[1] * gh / guide.shape[0]), gh))
            img[img.shape[0] - gh:, img.shape[1] - g.shape[1]:] = g
        if len(pts) >= len(prompts):
            lines = ["All points clicked.  ENTER accept   BACKSPACE undo   R restart   N not usable"]
        else:
            lines = [f"Click {len(pts) + 1}/{len(prompts)}: {prompts[len(pts)]}",
                     "BACKSPACE undo   R restart   N meter not usable in this view   Q quit"]
        show(banner(img, lines))
        k = wait_key()
        if k in KEY_BACK and clicks.pts:
            clicks.pts.pop()
        elif k in (ord("r"), ord("R")):
            return "restart"
        elif k in (ord("n"), ord("N")):
            return "notusable"
        elif k in (ord("q"), ord("Q")):
            return "quit"
        elif k in KEY_ENTER and len(pts) >= len(prompts):
            return pts[:len(prompts)]


def guide_crop(entry, ref_img, view):
    """Small picture of the previous session's marks, shown in the corner as a reminder of the click order."""
    v = (entry.get("views") or {}).get(view) if entry else None
    if not v:
        return None
    pts = view_points(v)
    x0, y0 = np.maximum(pts.min(0) - 60, 0).astype(int)
    x1, y1 = (pts.max(0) + 60).astype(int)
    part = split(ref_img)[view][y0:y1, x0:x1].copy()
    return draw_view(part, v, offset=(x0, y0))


def mark_view(view_img, view, meter_cfg, centre, guide):
    while True:
        if meter_cfg["type"] == "dial":
            ids = [d["id"] for d in meter_cfg["dials"]]
            prompts = [f"centre of dial {i}  ({meter_cfg['click_order']})" for i in ids]
            prompts += ["edge (rim) of dial d1", "TOP LEFT corner of the white meter face",
                        "TOP RIGHT corner of the white meter face"]
            r = zoom_clicks(view_img, centre, prompts, guide)
            if isinstance(r, str):
                if r == "restart":
                    continue
                return r
            n = len(ids)
            return finish_dial_view(r[:n], r[n], r[n + 1], r[n + 2])
        windows = []
        for w in meter_cfg["windows"]:
            corners = ["top left", "top right", "bottom right", "bottom left"]
            r = zoom_clicks(view_img, centre, [f"{w['name']} wheel row: {c} corner"
                                               + (" (N if not visible)" if w.get("optional") else "")
                                               for c in corners], guide)
            if r == "notusable" and w.get("optional"):
                continue
            if isinstance(r, str):
                if r == "restart":
                    windows = None
                    break
                return r
            windows.append({"name": w["name"], "wheels": w["wheels"],
                            "corners": [[round(x, 1), round(y, 1)] for x, y in r]})
        if windows is None:
            continue
        return {"windows": windows}


def mark_session(entry, img, meters, prev):
    """Interactive marking of one session. Returns the updated entry, or 'quit'."""
    views = split(img)
    info = f"{entry['key']}: {entry['start'][:16]} to {entry['end'][:16]}, {entry['n_clips']} clips"

    # 1. try automatic transfer from the previous marked session of the same camera (or any camera)
    if prev is not None:
        prev_img = cv2.imread(str(prev["_ref_path"]))
        proposed, quality = {}, []
        for name in ("top", "bottom"):
            pv = (prev.get("views") or {}).get(name)
            if pv is not None and prev_img is not None:
                v, how = transfer(split(prev_img)[name], pv, views[name])
                quality.append(f"{name}: {how}" + ("" if v else " (failed)"))
                if v:
                    proposed[name] = v
        if proposed:
            trial = dict(entry, meter=prev["meter"], views=proposed, method="transferred")
            k = ask_overview(marked_image(img, trial),
                             [info, f"Marks carried over from {prev['key']} ({'; '.join(quality)})",
                              "Check every circle sits on its dial and the yellow lines point to 12 o'clock.",
                              "ENTER accept   D mark dial meter by hand   C mark counter by hand   X skip   Q quit"])[1]
            if k in KEY_ENTER:
                return trial
            if k in (ord("q"), ord("Q")):
                return "quit"
            if k in (ord("x"), ord("X")):
                return dict(entry, status="skipped", views={}, method="skipped")
            meter_key = {ord("d"): "dial", ord("D"): "dial", ord("c"): "counter", ord("C"): "counter"}.get(k)
            if meter_key is None:
                return mark_session(entry, img, meters, None)
        else:
            meter_key = None
    else:
        meter_key = None

    # 2. choose the meter type
    while meter_key is None:
        k = ask_overview(img, [info, "Which meter is this?   D dial meter (Shipping)   C counter meter (NCL)",
                               "X skip this session (unusable or too short)   Q save and quit"])[1]
        if k in (ord("q"), ord("Q")):
            return "quit"
        if k in (ord("x"), ord("X")):
            return dict(entry, status="skipped", views={}, method="skipped")
        meter_key = {ord("d"): "dial", ord("D"): "dial", ord("c"): "counter", ord("C"): "counter"}.get(k)
    meter = next(m for m, cfg in meters.items() if not m.startswith("_") and cfg["type"] == meter_key)

    # 3. mark each view
    marked = {}
    for name in ("top", "bottom"):
        while True:
            kind, val = ask_overview(img, [info, f"{meter}: click on the meter in the {name.upper()} view to zoom in",
                                           f"N the meter is not usable in the {name} view   Q quit"],
                                     allow_click=True)
            if kind == "key":
                if val in (ord("n"), ord("N")):
                    break
                if val in (ord("q"), ord("Q")):
                    return "quit"
                continue
            view, x, y = val
            if view != name:
                continue
            same = prev is not None and prev.get("meter") == meter
            guide = guide_crop(prev, cv2.imread(str(prev["_ref_path"])), name) if same else None
            r = mark_view(views[name], name, meters[meter], (x, y), guide)
            if r == "quit":
                return "quit"
            if r != "notusable":
                marked[name] = r
            break
    trial = dict(entry, meter=meter, views=marked, method="manual")
    k = ask_overview(marked_image(img, trial), [info, "Check the marks.  ENTER save   R redo this session   Q quit"])[1]
    if k in (ord("r"), ord("R")):
        return mark_session(entry, img, meters, None)
    if k in (ord("q"), ord("Q")):
        return "quit"
    return trial


# ---------------------------------------------------------------- main

def save(marks_path, marks):
    clean = {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in marks.items()}
    marks_path.write_text(json.dumps({"sessions": clean}, indent=1))


def review(out_dir, marks):
    tiles = []
    for key, e in marks.items():
        p = out_dir / e.get("ref_image", "")
        if e.get("status") == "skipped" or not p.exists():
            continue
        img = marked_image(cv2.imread(str(p)), e)
        cv2.imwrite(str(p).replace(".jpg", "_marked.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        tiles.append(cv2.resize(img, (576, 648)))
    if tiles:
        cols = 4
        while len(tiles) % cols:
            tiles.append(np.zeros_like(tiles[0]))
        grid = np.vstack([np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)])
        cv2.imwrite(str(out_dir / "review.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 85])
        print(f"Check image: {out_dir / 'review.jpg'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path, help="the Stage 1 results folder (contains one folder per camera)")
    ap.add_argument("--meters", type=Path, default=HERE / "meters.json")
    ap.add_argument("--list", action="store_true", help="list sessions and reference clips only")
    ap.add_argument("--redo", nargs="*", default=[], help="session keys to mark again, e.g. CH4IMNY_Camera/2")
    ap.add_argument("--review", action="store_true", help="only rebuild the check images")
    args = ap.parse_args()

    results = args.results.expanduser()
    out_dir = results / "stage2"
    (out_dir / "refs").mkdir(parents=True, exist_ok=True)
    marks_path = out_dir / "marks.json"
    meters = json.loads(args.meters.read_text())
    marks = json.loads(marks_path.read_text())["sessions"] if marks_path.exists() else {}
    for k, e in marks.items():
        e["_ref_path"] = out_dir / e["ref_image"]

    sessions = load_sessions(results)
    if not sessions:
        sys.exit(f"No sessions.csv found under {results}. Run stage1.py first.")

    if args.review:
        review(out_dir, marks)
        return

    print(f"{'session':<22}{'start':<18}{'end':<18}{'clips':>6}  reference clip / status")
    for s in sessions:
        ref = pick_reference_clip(s["clips"])
        s["ref"] = ref
        status = marks.get(s["key"], {}).get("method", "not marked")
        print(f"{s['key']:<22}{s['start'][:16]:<18}{s['end'][:16]:<18}{len(s['clips']):>6}  "
              f"{(ref['start_local'][:16] if ref else 'NO USABLE CLIP'):<18}{status}")
    if args.list:
        return

    cv2.namedWindow(WIN, cv2.WINDOW_AUTOSIZE)
    prev = None
    for s in sessions:
        done = marks.get(s["key"])
        if done and s["key"] not in args.redo:
            if done.get("views"):
                prev = done
            continue
        if not s["ref"]:
            print(f"{s['key']}: no usable clip, skipped")
            continue
        ref_name = f"refs/{s['camera']}_s{s['session']}.jpg"
        img = extract_frame(s["ref"]["path"], out_dir / ref_name)
        if img is None:
            print(f"{s['key']}: could not read a frame from {s['ref']['path']}, skipped")
            continue
        entry = {"key": s["key"], "camera": s["camera"], "session": s["session"], "start": s["start"],
                 "end": s["end"], "n_clips": len(s["clips"]), "ref_clip": s["ref"]["path"],
                 "ref_time": s["ref"]["start_local"], "ref_image": ref_name, "_ref_path": out_dir / ref_name}
        r = mark_session(entry, img, meters, prev)
        if r == "quit":
            print("Saved. Run the same command again to continue.")
            break
        r.pop("status", None) if r.get("views") else None
        marks[s["key"]] = r
        save(marks_path, marks)
        print(f"{s['key']}: {r.get('method')} {r.get('meter', '')} views={list((r.get('views') or {}).keys())}")
        if r.get("views"):
            prev = r
    cv2.destroyAllWindows()
    save(marks_path, marks)
    review(out_dir, marks)


if __name__ == "__main__":
    main()

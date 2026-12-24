"""
Stage 1 of the gas meter pipeline: inventory + quality checks for every WYZE clip.

    python stage1.py ~/lamont/data --out ~/lamont/results --workers 4
    python stage1.py /Volumes/DRIVE_A/footage /Volumes/DRIVE_B/footage --out ~/lamont/results   (several folders)
    python stage1.py ~/lamont/data --out ~/lamont/results/test --days 2026-04-22      (quick test on one day)

Expected layout (any depth is fine, the camera is the first folder under the data root):
    data/CH4IMNY_Camera/2026-04-22/1776866378470-60000-allday.mp4
    data/CH4IMNY_Camera_2/2026-04-26/...
File names are <clip start, epoch ms>-<clip length, ms>-allday.mp4. Day folders are UTC dates.

What it does per clip (in parallel, resumable: rerun the same command after a crash and it continues):
    * start time from the file name (epoch minus 1 s, matching the on screen clock, as in the pilot)
    * length, fps, resolution from ffprobe
    * fast bitstream check for corruption; if corrupt, counts how many frames actually decode
    * decodes only the keyframes (one every 4 s, 15 per clip) at half resolution, then for the top
      and bottom camera views separately: brightness, colour (infrared detection), sharpness,
      frame to frame motion (person or object in front), frozen video
    * compares its first keyframe with the previous clip's last keyframe: shift in pixels and
      similarity (camera moved or view blocked)
    * saves one sample frame per hour

Outputs in --out/<camera>/:
    clips.csv        one row per clip, all metrics and flags (this is the master index for later stages)
    gaps.csv         missing footage longer than 90 s
    sessions.csv     periods with no camera move (each needs one reference image later)
    daylight.csv     per day: when the scene brightens/darkens vs. actual sunrise/sunset (clock check)
    summary.txt      totals, coverage, flag counts
    frames/          one sample frame per hour
    _cache.jsonl     raw per clip results (used for resuming; safe to delete to start over)

Requires: ffmpeg + ffprobe on PATH, pip install opencv-python numpy
"""
import argparse
import csv
import json
import math
import re
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import os
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")   # silence decoder noise from corrupt clips
import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clipsource as CS  # noqa: E402

LOCAL_TZ = ZoneInfo("America/New_York")
SITE_LAT, SITE_LON = 41.004, -73.909          # Lamont Doherty Earth Observatory, for the clock check
VIEW_W, VIEW_H = 1152, 1296                   # keyframes decoded at half resolution (both views stacked)
SMALL = (192, 108)                            # one view, downscaled, for scene comparison
SCALE_TO_FULL = 2304 / SMALL[0]

THRESHOLDS = dict(
    min_decode_ratio=0.98,     # below: partial_decode
    max_frozen_ratio=0.5,      # share of identical consecutive keyframes above which: frozen_video
    min_sharpness=100.0,       # below: blurry (half res Laplacian variance; clear daytime is ~5000; TUNE on your data)
    max_motion=25.0,           # above: occlusion_or_motion
    max_shift_px=20.0,         # above: camera_moved_or_blocked (full resolution pixels)
    min_scene_corr=0.80,       # below: camera_moved_or_blocked
    infrared_saturation=8.0,   # mean HSV saturation below this = infrared (night vision) frame
    gap_report_s=90.0,         # gaps longer than this go into gaps.csv
)


# ---------------------------------------------------------------- per clip work (runs in workers)

def parse_time(path):
    stem = CS.stem(str(path))
    m = re.search(r"(\d{13})-(\d+)-[a-z]+$", stem)
    if m:
        t = datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).astimezone(LOCAL_TZ)
        return t - timedelta(seconds=1), "wyze_epoch_minus_1s"
    m = re.search(r"(?<!\d)(\d{13}|\d{10})(?!\d)", stem)
    if m:
        v = int(m.group(1))
        t = datetime.fromtimestamp(v / 1000 if len(m.group(1)) == 13 else v, tz=timezone.utc)
        return t.astimezone(LOCAL_TZ) - timedelta(seconds=1), "epoch_minus_1s"
    return None, "unparsed"


def run(cmd, timeout=180):
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


def probe(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height,avg_frame_rate,nb_frames:format=duration",
               "-of", "json", str(path)], 60)
    info = json.loads(out.stdout or b"{}")
    s = (info.get("streams") or [{}])[0]
    num, _, den = (s.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den) if den and float(den) else 0.0
    return {"width": s.get("width"), "height": s.get("height"), "fps": round(fps, 2),
            "expected_frames": int(s.get("nb_frames") or 0),
            "duration_s": round(float((info.get("format") or {}).get("duration") or 0), 2)}


def stream_errors(path):
    out = run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-f", "null", "-"])
    return len([l for l in out.stderr.decode(errors="ignore").splitlines() if l.strip()])


def count_decodable(path):
    """Frames ffmpeg can actually decode. (OpenCV stops at the first damaged frame and badly
    undercounts, so it must not be used for this, nor for reading corrupt clips later.)"""
    try:
        out = run(["ffprobe", "-v", "quiet", "-count_frames", "-select_streams", "v:0",
                   "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)], 300)
        return int(out.stdout.decode().strip().split(",")[0] or 0)
    except Exception:
        return 0


_SYNC_ARGS = None


def sync_args():
    """Newer ffmpeg (5.1+) uses -fps_mode; older ones only know -vsync. Detect once per process."""
    global _SYNC_ARGS
    if _SYNC_ARGS is None:
        try:
            h = subprocess.run(["ffmpeg", "-hide_banner", "-h", "full"], capture_output=True, timeout=30).stdout
            _SYNC_ARGS = ["-fps_mode", "passthrough"] if b"-fps_mode" in h else ["-vsync", "0"]
        except Exception:
            _SYNC_ARGS = ["-vsync", "0"]
    return _SYNC_ARGS


def keyframes(path, extra_args=()):
    """Decode keyframes only, at half resolution. Returns (array (n, H, W, 3), ffmpeg error text)."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin", *extra_args, "-skip_frame", "nokey", "-i", str(path),
           "-vf", f"scale={VIEW_W}:{VIEW_H}", *sync_args(), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    try:
        p = run(cmd)
    except subprocess.TimeoutExpired:
        return np.empty((0, VIEW_H, VIEW_W, 3), np.uint8), "timeout"
    raw, err = p.stdout, p.stderr.decode(errors="ignore").strip()
    n = len(raw) // (VIEW_H * VIEW_W * 3)
    frames = np.frombuffer(raw[: n * VIEW_H * VIEW_W * 3], np.uint8).reshape(n, VIEW_H, VIEW_W, 3)
    return frames, err[-500:]


def views(frame):
    h = frame.shape[0] // 2
    return {"top": frame[:h], "bottom": frame[h:]}


def small_norm(img):
    g = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), SMALL, interpolation=cv2.INTER_AREA).astype(np.float32)
    return (g - g.mean()) / (g.std() + 1e-6)


def analyse(job):
    path, prev_path, frames_dir = job[0], job[1], job[2]
    try:
        with CS.ffmpeg_input(path) as inp:
            if prev_path:
                with CS.ffmpeg_input(prev_path) as prev_inp:
                    return _analyse(path, inp, prev_inp, frames_dir, prev_path)
            return _analyse(path, inp, None, frames_dir, prev_path)
    except Exception as e:
        return {"path": path, "prev_path": prev_path, "start_local": "", "time_source": "unparsed",
                "width": None, "stream_errors": -1, "frames_decoded": 0, "views": {},
                "error": f"could not read: {e}"}


def _analyse(path, inp, prev_inp, frames_dir, prev_path):
    r = {"path": path, "prev_path": prev_path}
    t, src = parse_time(path)
    if src == "unparsed":
        t2, _ = parse_time(Path(path).name)
        t = t2 or t
    r["start_local"] = t.isoformat() if t else ""
    r["time_source"] = src
    try:
        r.update(probe(inp))
    except Exception as e:
        r.update({"width": None, "error": f"probe: {e}"})
    try:
        r["size_mb"] = round(CS.size_bytes(path) / 1e6, 2)
    except Exception:
        r["size_mb"] = ""
    if not r.get("width"):
        r["stream_errors"], r["frames_decoded"], r["views"] = -1, 0, {}
        return r

    r["stream_errors"] = stream_errors(inp)
    r["frames_decoded"] = count_decodable(inp) if r["stream_errors"] else r["expected_frames"]
    r["count_method"] = "ffprobe"

    kf, err = keyframes(inp)
    r["keyframes"] = len(kf)
    if err:
        r["ffmpeg_error"] = err
    r["views"] = {}
    if len(kf) == 0:
        return r

    same = 0
    for i in range(1, len(kf)):
        if np.array_equal(kf[i][::16, ::16], kf[i - 1][::16, ::16]):
            same += 1
    r["frozen_ratio"] = round(same / max(len(kf) - 1, 1), 3)

    prev_last = None
    if prev_inp:
        pk, _ = keyframes(prev_inp, ["-sseof", "-4.5"])
        prev_last = pk[-1] if len(pk) else None

    for name in ("top", "bottom"):
        vs = [views(f)[name] for f in kf]
        greys = [cv2.cvtColor(v, cv2.COLOR_BGR2GRAY) for v in vs]
        smalls = [small_norm(v) for v in vs]
        sat = [float(cv2.cvtColor(v, cv2.COLOR_BGR2HSV)[..., 1].mean()) for v in vs]
        sharp = [float(cv2.Laplacian(g, cv2.CV_64F).var()) for g in greys]
        motion = max([float(np.abs(smalls[i] - smalls[i - 1]).mean() * 100) for i in range(1, len(smalls))] or [0.0])
        v = {"brightness": round(float(np.mean([g.mean() for g in greys])), 1),
             "saturation": round(float(np.mean(sat)), 1),
             "sharpness": round(float(np.median(sharp)), 1),
             "max_motion": round(motion, 1)}
        if len(smalls) > 1:
            (dx, dy), _ = cv2.phaseCorrelate(smalls[0], smalls[-1])
            v["in_clip_shift_px"] = round(float(np.hypot(dx, dy) * SCALE_TO_FULL), 1)
        if prev_last is not None:
            a = small_norm(views(prev_last)[name])
            (dx, dy), _ = cv2.phaseCorrelate(a, smalls[0])
            v["shift_px"] = round(float(np.hypot(dx, dy) * SCALE_TO_FULL), 1)
            v["scene_corr"] = round(float((a * smalls[0]).mean()), 3)
        r["views"][name] = v

    if t and t.minute == 0 and frames_dir:
        out = Path(frames_dir) / f"{t.strftime('%Y%m%d_%H%M')}.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out), kf[len(kf) // 2], [cv2.IMWRITE_JPEG_QUALITY, 85])
    return r


# ---------------------------------------------------------------- flags, sessions, outputs (main process)

def flags_for(r, th):
    f = []
    if r.get("stream_errors", 0) < 0 or not r.get("width"):
        return ["unreadable"]
    if r.get("time_source") == "unparsed":
        f.append("no_timestamp")
    if r.get("expected_frames") and r["frames_decoded"] / r["expected_frames"] < th["min_decode_ratio"]:
        f.append("partial_decode")
    elif r.get("stream_errors", 0) > 0:
        f.append("minor_corruption")      # some damaged frames, but 98%+ still decode
    if r.get("duration_s") and abs(r["duration_s"] - 60) > 5:
        f.append("odd_length")
    if not r.get("views"):
        f.append("no_frames")
        return f
    if r.get("frozen_ratio", 0) > th["max_frozen_ratio"]:
        f.append("frozen_video")
    for name, v in r["views"].items():
        if v["sharpness"] < th["min_sharpness"]:
            f.append(f"{name}:blurry")
        if v["max_motion"] > th["max_motion"]:
            f.append(f"{name}:occlusion_or_motion")
        if v.get("in_clip_shift_px", 0) > th["max_shift_px"]:
            f.append(f"{name}:camera_moved_in_clip")
        if "shift_px" in v and (v["shift_px"] > th["max_shift_px"] or v["scene_corr"] < th["min_scene_corr"]):
            f.append(f"{name}:camera_moved_or_blocked")
    return f


def sun_times(d: date, lat=SITE_LAT, lon=SITE_LON):
    """Approximate sunrise/sunset (NOAA algorithm), returned as local datetimes. Good to a few minutes."""
    n = d.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(math.radians(lat)) * math.cos(decl))
                                - math.tan(math.radians(lat)) * math.tan(decl)))
    base = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    rise = base + timedelta(minutes=720 - 4 * (lon + ha) - eqt)
    sset = base + timedelta(minutes=720 - 4 * (lon - ha) - eqt)
    return rise.astimezone(LOCAL_TZ), sset.astimezone(LOCAL_TZ)


def write_csv(path, rows, fields):
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def finish_camera(cam, results, out, th):
    rows = []
    for r in results:
        row = {k: r.get(k, "") for k in ("path", "start_local", "time_source", "duration_s", "fps", "width",
                                          "height", "size_mb", "stream_errors", "frames_decoded",
                                          "expected_frames", "keyframes", "frozen_ratio")}
        for name, v in (r.get("views") or {}).items():
            for k, val in v.items():
                row[f"{name}_{k}"] = val
        ir = [v["saturation"] < th["infrared_saturation"] for v in (r.get("views") or {}).values()]
        row["is_infrared"] = bool(ir) and all(ir)
        row["flags"] = ";".join(flags_for(r, th))
        rows.append(row)
    rows.sort(key=lambda x: x["start_local"] or "~")

    prev_end = None
    for row in rows:
        row["gap_before_s"] = ""
        if row["start_local"] and row["duration_s"]:
            t = datetime.fromisoformat(row["start_local"])
            if prev_end is not None:
                row["gap_before_s"] = round((t - prev_end).total_seconds(), 1)
            prev_end = t + timedelta(seconds=float(row["duration_s"]))

    view_cols = [f"{n}_{k}" for n in ("top", "bottom")
                 for k in ("brightness", "saturation", "sharpness", "max_motion", "in_clip_shift_px",
                           "shift_px", "scene_corr")]
    fields = ["path", "start_local", "gap_before_s", "duration_s", "flags", "is_infrared", "stream_errors",
              "frames_decoded", "expected_frames", "keyframes", "frozen_ratio", *view_cols,
              "fps", "width", "height", "size_mb", "time_source"]
    write_csv(out / "clips.csv", rows, fields)

    gaps = [{"gap_start_after": rows[i - 1]["start_local"], "next_clip_start": r["start_local"],
             "missing_minutes": round(r["gap_before_s"] / 60, 1),
             "after_clip": rows[i - 1]["path"], "before_clip": r["path"]}
            for i, r in enumerate(rows) if r["gap_before_s"] != "" and r["gap_before_s"] > th["gap_report_s"]]
    write_csv(out / "gaps.csv", gaps, ["gap_start_after", "next_clip_start", "missing_minutes",
                                       "after_clip", "before_clip"])

    sessions, sid, start = [], 0, rows[0]["start_local"] if rows else ""
    for i, r in enumerate(rows):
        if i and "camera_moved_or_blocked" in r["flags"]:
            sessions.append({"session": sid, "start": start, "last_clip_start": rows[i - 1]["start_local"],
                             "clips": None})
            sid, start = sid + 1, r["start_local"]
        if "camera_moved_in_clip" in r["flags"] and i + 1 < len(rows):
            # the clip with the move ends the old session; the next clip starts a new one
            sessions.append({"session": sid, "start": start, "last_clip_start": r["start_local"],
                             "clips": None})
            sid, start = sid + 1, rows[i + 1]["start_local"]
    if rows:
        sessions.append({"session": sid, "start": start, "last_clip_start": rows[-1]["start_local"], "clips": None})
    for s in sessions:
        s["clips"] = sum(1 for r in rows if s["start"] <= r["start_local"] <= s["last_clip_start"])
    write_csv(out / "sessions.csv", sessions, ["session", "start", "last_clip_start", "clips"])

    # Clock check: when does the scene go dark / light, compared with real sunset / sunrise?
    # (This camera never switches to infrared: the meter is lit at night, so brightness is used.)
    pts = []
    for r in rows:
        b = [r.get(f"{v}_brightness") for v in ("top", "bottom")]
        b = [x for x in b if x not in ("", None)]
        if r["start_local"] and b:
            pts.append((datetime.fromisoformat(r["start_local"]), float(np.mean(b))))
    day_rows = []
    if len(pts) > 20:
        night = np.median([b for t, b in pts if 0 <= t.hour < 4] or [np.nan])
        day = np.median([b for t, b in pts if 11 <= t.hour < 15] or [np.nan])
        level = (night + day) / 2 if np.isfinite(night) and np.isfinite(day) else None
        smooth = []                                        # 5 clip running median, robust to one odd clip
        for i in range(len(pts)):
            w = [b for _, b in pts[max(0, i - 2): i + 3]]
            smooth.append((pts[i][0], float(np.median(w))))
        by_day = {}
        for t, b in smooth:
            by_day.setdefault(t.date(), []).append((t, b))
        for d, ps in sorted(by_day.items()):
            rise, sset = sun_times(d)
            light = dark = None
            if level is not None:
                for (t0, b0), (t1, b1) in zip(ps, ps[1:]):
                    if 3 <= t0.hour < 10 and b0 < level <= b1 and light is None:
                        light = t1
                    if 16 <= t0.hour < 23 and b0 >= level > b1 and dark is None:
                        dark = t1
            day_rows.append({
                "date": d.isoformat(), "clips": len(ps),
                "sunrise": rise.strftime("%H:%M"), "scene_brightens": light.strftime("%H:%M") if light else "",
                "brightens_minus_sunrise_min": round((light - rise).total_seconds() / 60) if light else "",
                "sunset": sset.strftime("%H:%M"), "scene_darkens": dark.strftime("%H:%M") if dark else "",
                "darkens_minus_sunset_min": round((dark - sset).total_seconds() / 60) if dark else ""})
    write_csv(out / "daylight.csv", day_rows, ["date", "clips", "sunrise", "scene_brightens",
                                               "brightens_minus_sunrise_min", "sunset", "scene_darkens",
                                               "darkens_minus_sunset_min"])
    offs = [r[k] for r in day_rows for k in ("brightens_minus_sunrise_min", "darkens_minus_sunset_min")
            if r[k] != ""]
    clock_line = (f"Clock check: scene light changes are a median {np.median(offs):+.0f} min from sunrise/sunset "
                  f"({len(offs)} transitions; within about 15 min means the clock is fine)") if offs \
        else "Clock check: no day/night transitions found"

    counts = {}
    for r in rows:
        for f in filter(None, r["flags"].split(";")):
            counts[f] = counts.get(f, 0) + 1
    timed = [r for r in rows if r["start_local"]]
    lines = [f"Camera: {cam}", f"Clips: {len(rows)}",
             f"Total size: {sum(float(r['size_mb'] or 0) for r in rows) / 1000:.1f} GB"]
    if timed:
        t0, t1 = datetime.fromisoformat(timed[0]["start_local"]), datetime.fromisoformat(timed[-1]["start_local"])
        span = (t1 - t0).total_seconds() / 60 + 1
        lines += [f"Time range: {t0:%Y-%m-%d %H:%M} to {t1:%Y-%m-%d %H:%M} (local)",
                  f"Coverage: {len(timed)} clips over {span:.0f} minutes ({100 * len(timed) / span:.1f}%)",
                  f"Gaps over {th['gap_report_s']:.0f} s: {len(gaps)}, "
                  f"{sum(g['missing_minutes'] for g in gaps):.0f} missing minutes"]
    lines += [clock_line, f"Camera sessions: {len(sessions)}",
              f"Clips with no flags: {sum(1 for r in rows if not r['flags'])}",
              "Flag counts:"] + ([f"  {k}: {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])] or ["  none"])
    per_day = {}
    for r in timed:
        per_day[r["start_local"][:10]] = per_day.get(r["start_local"][:10], 0) + 1
    lines += ["Clips per day (local date):"] + [f"  {d}: {n}" for d, n in sorted(per_day.items())]
    (out / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data_root", type=Path, nargs="+",
                    help="one or more footage folders (e.g. on different hard drives); the same camera folder "
                         "name on several drives is treated as one camera")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--days", nargs="*", help="only these day folders, e.g. 2026-04-22 (for testing)")
    ap.add_argument("--redo", action="store_true", help="ignore cached results and reprocess everything")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if subprocess.run(["which", tool], capture_output=True).returncode:
            sys.exit(f"{tool} not found. Install with: brew install ffmpeg")

    roots = [r.expanduser().resolve() for r in args.data_root]
    missing = [str(r) for r in roots if not r.exists()]
    if missing:
        sys.exit("Footage folder(s) not found (is the drive plugged in?): " + ", ".join(missing))
    found, read_problems = CS.discover(roots, cache_dir=args.out.expanduser() / "_archive_index")
    cam_of = dict(found)
    every = sorted(cam_of)
    hidden = [p for p in every if CS.name(p).startswith(".")]          # half written / system files
    clips = [p for p in every if not CS.name(p).startswith(".")]
    if args.days:
        clips = [p for p in clips if CS.folder(p) in args.days]
        hidden = [p for p in hidden if CS.folder(p) in args.days]
    if hidden:
        print(f"Skipping {len(hidden)} hidden file(s) (names starting with '.'; half written by the camera):")
        for p in hidden[:10]:
            print(f"  {CS.short(p)}")
    if not clips:
        sys.exit(f"No .mp4 files found under {', '.join(map(str, roots))}" + (f" for days {args.days}" if args.days else ""))

    # Self test: make sure frames actually decode on this machine before processing thousands of clips.
    # Try up to 5 clips spread through the data, so a single damaged file does not stop the run.
    picks = [clips[int(k * (len(clips) - 1) / 4)] for k in range(5)] if len(clips) >= 5 else clips
    ok, last_err = None, ""
    for test in dict.fromkeys(picks):
        with CS.ffmpeg_input(test) as inp:
            probe_frames, last_err = keyframes(inp)
        if len(probe_frames):
            ok = (test, len(probe_frames))
            break
    if not ok:
        sys.exit(f"Self test failed: could not decode frames from any of {len(set(picks))} test clips.\n"
                 f"Last ffmpeg message:\n  {last_err or '(nothing)'}\n"
                 f"Check: ffmpeg -version   (paste the output and this message to get help)")
    print(f"Self test OK: decoded {ok[1]} keyframes from {CS.short(ok[0])} using {' '.join(sync_args())}")

    hidden_times = {}
    for p in hidden:
        t = parse_time(p)[0]
        if t:
            hidden_times.setdefault(cam_of[p], []).append(t)

    cams = {}
    for p in clips:
        cams.setdefault(cam_of[p], []).append(p)

    for cam, paths in cams.items():
        out = args.out.expanduser() / cam
        out.mkdir(parents=True, exist_ok=True)
        cache = out / "_cache.jsonl"
        done = {}
        if cache.exists() and not args.redo:
            for line in cache.read_text().splitlines():
                try:
                    r = json.loads(line)
                    if r.get("width") and not r.get("views"):
                        continue          # readable file but no frames decoded last time: retry it
                    if r.get("stream_errors", 0) > 0 and r.get("count_method") != "ffprobe":
                        continue          # corrupt clip counted with the old method: recount it
                    done[r["path"]] = r
                except Exception:
                    pass
        paths.sort(key=lambda p: (parse_time(p)[0] or datetime.max.replace(tzinfo=LOCAL_TZ)).isoformat())

        def unreadable(p):
            r = done.get(str(p))
            return r is not None and not r.get("width")

        def wanted_prev(i):
            for j in range(i - 1, -1, -1):          # nearest earlier clip that is not known to be unreadable
                if not unreadable(paths[j]):
                    return str(paths[j])
            return None

        # Two passes at most: the first run only learns which clips are unreadable as it goes,
        # so clips that followed one are redone once, compared with the last readable clip instead.
        for attempt in range(2):
            jobs = []
            for i, p in enumerate(paths):
                prev = wanted_prev(i)
                r = done.get(str(p))
                if r is not None and "prev_path" not in r:
                    # results from older versions: assume compared with the clip before, unless a hidden
                    # file sat between them (then it was compared with that hidden file and must be redone)
                    t_prev, t_this = (parse_time(paths[i - 1])[0] if i else None), parse_time(p)[0]
                    hid = any(t_prev and t_this and t_prev < h < t_this for h in hidden_times.get(cam, []))
                    old_prev = None if hid else (str(paths[i - 1]) if i else None)
                else:
                    old_prev = r.get("prev_path") if r else None
                if r is None or (r.get("width") and old_prev != prev):
                    jobs.append((str(p), prev, str(out / "frames")))
            if not jobs:
                break
            print(f"\n=== {cam}: {len(paths)} clips, {len(paths) - len(jobs)} already done, "
                  f"{len(jobs)} to process ===")
            t_start = time.time()
            with open(cache, "w" if (args.redo and attempt == 0) else "a") as fh, \
                    ProcessPoolExecutor(args.workers) as ex:
                futs = [ex.submit(analyse, j) for j in jobs]
                for i, fut in enumerate(as_completed(futs), 1):
                    try:
                        r = fut.result()
                    except Exception as e:
                        print(f"  error: {e}")
                        continue
                    done[r["path"]] = r
                    fh.write(json.dumps(r) + "\n")
                    fh.flush()
                    if i % 50 == 0 or i == len(jobs):
                        el = time.time() - t_start
                        eta = el / i * (len(jobs) - i)
                        print(f"  {i}/{len(jobs)} clips | {el / 60:.1f} min elapsed | about {eta / 60:.0f} min left",
                              flush=True)
        finish_camera(cam, [done[str(p)] for p in paths if str(p) in done], out, THRESHOLDS)
        print(f"Results written to {out}")
        for p in paths:
            r = done.get(str(p))
            if r is None:
                read_problems.append((CS.short(p), "not processed (worker error)"))
                continue
            bad = [f for f in flags_for(r, THRESHOLDS) if f in ("unreadable", "no_frames", "partial_decode")]
            if bad:
                why = r.get("error") or r.get("ffmpeg_error") or ""
                detail = {"unreadable": "cannot be read at all", "no_frames": "no picture could be decoded",
                          "partial_decode": f"only {r.get('frames_decoded', 0)} of {r.get('expected_frames', 0)} "
                                            f"frames decode"}[bad[0]]
                read_problems.append((CS.short(p), detail + (f" ({why.splitlines()[-1][:150]})" if why else "")))

    # every file or clip that could not be read (fully), in one place
    out_root = args.out.expanduser()
    write_csv(out_root / "read_problems.csv", [{"file": f, "problem": pr} for f, pr in read_problems], ["file", "problem"])
    lines = [f"Files and clips with read problems: {len(read_problems)}"] + \
            [f"  {f}: {pr}" for f, pr in read_problems[:200]] + \
            ([f"  ... and {len(read_problems) - 200} more (see read_problems.csv)"] if len(read_problems) > 200 else [])
    (out_root / "read_problems.txt").write_text("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines[:30]))


if __name__ == "__main__":
    main()

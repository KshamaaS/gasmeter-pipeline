"""
Stage 4 (number wheel counter meters, e.g. the NCL Roots meter): 1 second readings.

    python3 stage4_counter.py ~/lamont/results --workers 8 [--settings settings_may2026.json]

Uses the Stage 1 clip lists and the Stage 2 counter window positions (results/stage2/marks.json,
sessions with status "counter"). Known readings come from the settings file.

How it works
  1. Per clip (parallel, cached, resumable): decode the camera views, correct the camera drift, straighten the
     counter window, and keep a picture of the counter every 5 seconds.
  2. Every clip's picture is lined up with the typical picture (the camera's own correction sometimes slips), and
     the wheel positions are measured from the footage. Only camera views that show the counter steadily are used.
  3. Every white wheel in every picture is compared with the meter model's digit shapes
     (refs/<meter>_digits.npz), which are first adapted to this footage.
  4. The whole number is decoded from all pictures together under the meter's rules: it never goes down, goes up
     one count at a time, and never faster than the meter's maximum flow. So a misread picture cannot shift the
     readings after it. Known readings (anchors) fix the digits that never change in the footage.
  5. Where the first decimal wheel can be read (daylight), it times the reading within each count (10 steps per
     count, used only where its pictures clearly show 0 to 9 in order; the whole counts are never changed by it).
  6. 1 second series: the reading passes each step at the moment the wheel changes, straight lines between.
     Known readings marked "check" are compared, never forced.

Outputs in results/stage4/ (times New York local, with a UTC column):
  ncl_readings_1s.csv     one row per second: meter reading (cu ft), counter as shown, gas used, flow,
                          quality, segment
  ncl_daily_summary.csv   gas used and coverage per day
  ncl_hourly.csv          gas used per hour
  ncl_gaps.csv            every gap and the gas used across it
  ncl_summary.txt         totals, checks, how well the pictures agree with the reading, data quality
  README_ncl_data.txt     column definitions for the people receiving the data
  plots/                  overview and one plot per day
  qc_counter.jpg          counter pictures through the period with the reading drawn on, for a visual check
  read_problems.csv       clips that could not be read
  cache/                  per clip intermediate results

No digit library yet (refs/<meter>_digits.npz): the digit shapes are made from the known readings in the settings
file (readings written down from the video, together showing all ten digits). Run once with
--save-library refs/<meter>_digits.npz to keep them for later footage.

Requires: ffmpeg on PATH; pip install opencv-python numpy matplotlib
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import settings as SETTINGS  # noqa: E402
import clipsource as CS  # noqa: E402
import perturb as PT  # noqa: E402
import counter_reader as CR  # noqa: E402

VIEW_H = 1296
FULL_W, FULL_H = 2304, 2592
CW, CH = 24, 32                  # straightened size of one wheel cell (pixels)
STRIP_EVERY_S = 5.0              # a picture of the whole strip this often
SEGMENT_BREAK_S = 120.0
METER = "ncl_counter"
PREFIX = "ncl"


# ======================================================================== per clip (parallel)

_REF = {}


def window_quad(corners, pad_frac=0.0):
    """Window corners (tl, tr, br, bl) grown up and down by pad_frac of the height, so a wheel's
    neighbouring digits are partly visible (better motion tracking)."""
    tl, tr, br, bl = [np.array(c, float) for c in corners]
    up_l, up_r = (tl - bl) * pad_frac, (tr - br) * pad_frac
    return np.float32([tl + up_l, tr + up_r, br - up_r, bl - up_l])


def strip_from(gray_view, corners, wheels, shift=(0.0, 0.0)):
    q = window_quad(corners) + np.float32(shift)
    dst = np.float32([[0, 0], [wheels * CW, 0], [wheels * CW, CH], [0, CH]])
    M = cv2.getPerspectiveTransform(q, dst)
    return cv2.warpPerspective(gray_view, M, (wheels * CW, CH), flags=cv2.INTER_AREA)


def profiles_of(strip, wheels):
    """(wheels, CH) brightness profiles over the middle half of each wheel cell."""
    out = np.empty((wheels, CH), np.float32)
    for w in range(wheels):
        out[w] = strip[:, w * CW + CW // 4: w * CW + 3 * CW // 4].mean(axis=1)
    return out


def view_shift(ref_v, img_v, corners, margin=70):
    """Small camera drift (dx, dy) of one view against the reference, around the counter window."""
    c = np.array(corners)
    x0, y0 = np.maximum(c.min(axis=0).astype(int) - margin, 0)
    x1, y1 = c.max(axis=0).astype(int) + margin
    a = ref_v[y0:y1, x0:x1].astype(np.float32)
    b = img_v[y0:y1, x0:x1].astype(np.float32)
    if a.size == 0 or a.shape != b.shape:
        return (0.0, 0.0), 0.0
    win = cv2.createHanningWindow(a.shape[::-1], cv2.CV_32F)
    (dx, dy), resp = cv2.phaseCorrelate(a, b, win)
    if resp < 0.05 or abs(dx) > margin * 0.8 or abs(dy) > margin * 0.8:
        return (0.0, 0.0), float(resp)
    return (float(dx), float(dy)), float(resp)


def clip_job(job):
    """Decode one clip, write its cache file. job = (path, t0_iso, ref_image, views, fps, out)."""
    path, t0, ref_image, views, fps, out = job
    if ref_image not in _REF:
        _REF.clear()
        r = cv2.imread(ref_image, cv2.IMREAD_GRAYSCALE)
        _REF[ref_image] = cv2.resize(r, (FULL_W, FULL_H)) if r is not None and r.shape != (FULL_H, FULL_W) else r
    ref = _REF[ref_image]
    src = CS.ffmpeg_input(path)
    inp = src.__enter__()
    cmd = ["ffmpeg", "-v", "error", "-i", inp, "-vf", f"fps={fps},scale={FULL_W}:{FULL_H}",
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    nbytes = FULL_W * FULL_H
    times, prof = [], {v: [] for v in views}
    strip_t, strips = [], {v: [] for v in views}
    shifts, resp = {}, {}
    i = 0
    next_strip = 0.0
    while True:
        buf = proc.stdout.read(nbytes)
        if len(buf) < nbytes:
            break
        g = np.frombuffer(buf, np.uint8).reshape(FULL_H, FULL_W)
        tsec = (i + 0.5) / fps
        keep_strip = tsec >= next_strip
        for v, geom in views.items():
            gv = g[:VIEW_H] if v == "top" else g[VIEW_H:]
            win = geom["windows"][0]
            if v not in shifts:
                rv = ref[:VIEW_H] if v == "top" else ref[VIEW_H:]
                shifts[v], resp[v] = view_shift(rv, gv, win["corners"]) if ref is not None else ((0.0, 0.0), 0.0)
            s = strip_from(gv, win["corners"], win["wheels"], shifts[v])
            prof[v].append(profiles_of(s, win["wheels"]))
            if keep_strip:
                strips[v].append(s)
        if keep_strip:
            strip_t.append(tsec)
            next_strip += STRIP_EVERY_S
        times.append(tsec)
        i += 1
    proc.wait()
    src.__exit__(None, None, None)
    meta = {"t0": t0, "path": path, "shifts": {v: list(s) for v, s in shifts.items()}, "resp": resp}
    arrays = {"times": np.array(times, np.float32), "strip_t": np.array(strip_t, np.float32),
              "meta": np.array(json.dumps(meta))}
    for v in views:
        wheels = views[v]["windows"][0]["wheels"]
        arrays[f"prof_{v}"] = np.array(prof[v], np.float16).reshape(-1, wheels, CH)
        arrays[f"strips_{v}"] = np.array(strips[v], np.uint8).reshape(-1, CH, wheels * CW)
    tmp = out + ".tmp.npz"
    np.savez_compressed(tmp, **arrays)
    os.replace(tmp, out)
    return len(times)


# ======================================================================== reading the digits

def strip_layout(strips, wheels, n_white):
    """Rows of the drum band and the centre of every wheel in the straightened strip, found from the
    footage: an evenly spaced comb of wheels placed so the whole number wheels sit on bright digits and the
    decimal wheels on darker ones. Returns (r0, r1, centres, spacing, found, contrast)."""
    med = np.median(strips.astype(np.float32), axis=0)
    rowm = med.mean(axis=1)
    hi, lo = np.percentile(rowm, 90), np.percentile(rowm, 10)
    band = np.where(rowm < hi - 0.3 * (hi - lo))[0]
    r0, r1 = (int(band[0]), int(band[-1]) + 1) if len(band) >= 6 else (0, strips.shape[1])
    h = np.convolve(med[r0:r1].mean(axis=0), np.ones(3) / 3, "same")
    width = len(h)
    x = np.arange(width)
    best = None
    off = np.arange(-2, 2.01, 1.0)
    for p in np.arange(15.0, 24.01, 0.125):
        for c0 in np.arange(3, width - (wheels - 1) * p - 1, 0.5):
            cw = c0 + p * np.arange(n_white)                  # the whole number wheels: bright digits, dark gaps
            v = np.interp((cw[:, None] + off).ravel(), x, h).mean()
            g = np.interp(((cw[:-1] + p / 2)[:, None] + 0.5 * off).ravel(), x, h).mean()
            score = v - g
            if best is None or score > best[0]:
                best = (score, p, c0)
    _, p, c0 = best
    cs = c0 + p * np.arange(wheels)
    contrast = float(np.interp(cs, x, h)[:n_white].min() - np.percentile(h, 20))
    return r0, r1, cs, float(p), contrast > 8, contrast




# ======================================================================== reading

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--out-name", default="stage4", help="output folder inside the results folder (default stage4)")
    ap.add_argument("--settings", type=Path, default=None)
    ap.add_argument("--save-library", type=Path, default=None,
                    help="also save the digit shapes adapted to this footage (a digit library for the meter model)")
    args = ap.parse_args()

    cfg_all = SETTINGS.load(args.settings)
    mcfg = cfg_all["meters"][METER]
    anchors = SETTINGS.readings(cfg_all, METER, "anchor")
    checks = SETTINGS.readings(cfg_all, METER, "check")
    max_rate = float(mcfg["max_flow_cuft_per_min"])
    print(f"Settings: {cfg_all['_file']} ({len(anchors)} known readings to use, {len(checks)} checks)")

    results = args.results.expanduser().resolve()
    out = results / args.out_name
    cache_root = results / "stage4" / "cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plots").mkdir(exist_ok=True)
    marks = json.loads((results / "stage2" / "marks.json").read_text())["sessions"]

    # ---------------- sessions and clips
    sessions = []
    for key, e in marks.items():
        if e.get("meter") != METER or e.get("status") != "counter":
            continue
        views = {v: g for v, g in e["views"].items() if g.get("windows")}
        clips = []
        with open(results / e["camera"] / "clips.csv") as fh:
            for r in csv.DictReader(fh):
                if e["start"] <= r["start_local"] <= e["end"] and r.get("width") and r.get("keyframes") not in ("0", ""):
                    if "camera_moved_in_clip" in (r.get("flags") or ""):
                        continue
                    clips.append(r)
        sessions.append({"key": key, "views": views, "clips": clips,
                         "ref": str(results / "stage2" / e["ref_image"])})
    if not sessions:
        sys.exit("No counter meter sessions in stage2/marks.json (status 'counter'). Run stage2_auto.py first.")
    print(f"{len(sessions)} counter sessions, {sum(len(s['clips']) for s in sessions)} clips")
    win0 = next(iter(sessions[0]["views"].values()))["windows"][0]
    wheels = int(win0["wheels"])
    if "decimals" in win0:
        decimals = int(win0["decimals"])
    else:                                 # Stage 2 results from before this was recorded: use the meter model
        model = json.loads((HERE / "meter_models.json").read_text())[METER]
        decimals = int(next(iter(model["views"].values()))["windows"][0].get("decimals", 0))
    n_white = wheels - decimals
    cuft_per_count = float(mcfg["cuft_per_count"])

    # ---------------- per clip work (unchanged; cached)
    read_problems = []
    jobs = []
    for s in sessions:
        cdir = cache_root / s["key"].replace("/", "_s")
        cdir.mkdir(parents=True, exist_ok=True)
        s["cache_dir"] = cdir
        for r in s["clips"]:
            cf = cdir / (CS.stem(r["path"]) + f"_fps{args.fps:g}.npz")
            if not cf.exists():
                jobs.append((r["path"], r["start_local"], s["ref"], s["views"], args.fps, str(cf)))
    if jobs:
        print(f"Processing {len(jobs)} clips with {args.workers} workers (cached clips are skipped) ...")
        t0 = time.time()
        with ProcessPoolExecutor(args.workers) as ex:
            futs = {ex.submit(clip_job, j): j[0] for j in jobs}
            for i, f in enumerate(as_completed(futs), 1):
                try:
                    f.result()
                except Exception as exc:
                    print(f"  clip failed: {CS.short(futs[f])}: {exc}")
                    read_problems.append((CS.short(futs[f]), f"could not be processed ({exc})"))
                if i % 100 == 0 or i == len(jobs):
                    el = time.time() - t0
                    print(f"  {i}/{len(jobs)} | {el / 60:.1f} min | about {el / i * (len(jobs) - i) / 60:.0f} min left",
                          flush=True)

    # ---------------- load the counter pictures (every 5 s, both views)
    T_l, S_l, SS_l, CL_l = [], {"top": [], "bottom": []}, [], []
    for si, s in enumerate(sessions):
        for r in s["clips"]:
            cf = s["cache_dir"] / (CS.stem(r["path"]) + f"_fps{args.fps:g}.npz")
            if not cf.exists():
                continue
            z = np.load(cf, allow_pickle=False)
            if len(z["strip_t"]) == 0:
                read_problems.append((CS.short(r["path"]), "no frames could be decoded"))
                continue
            if PT.drop_clip():
                continue
            base = datetime.fromisoformat(r["start_local"]).timestamp()
            T_l.append(base + z["strip_t"].astype(float))
            SS_l.append(np.full(len(z["strip_t"]), si))
            CL_l.append(np.full(len(z["strip_t"]), len(CL_l)))
            for v in S_l:
                key = f"strips_{v}"
                S_l[v].append(PT.strips(z[key]) if key in z and len(z[key]) == len(z["strip_t"])
                              else np.zeros((len(z["strip_t"]), CH, wheels * CW), np.uint8))
    if not T_l:
        sys.exit("No frames could be read from any clip.")
    T = np.concatenate(T_l)
    order = np.argsort(T, kind="stable")
    T = T[order]
    SESS = np.concatenate(SS_l)[order]
    STRIPS_ALL = {v: np.concatenate(S_l[v])[order] for v in S_l}
    CLIP = np.concatenate(CL_l)[order]
    # ---------------- the camera's position correction per clip is not always right (the strip can sit 10 to 20 px
    # off for a while): line up every clip's strip with the typical strip before the wheels are located
    n_moved = 0
    for v in STRIPS_ALL:
        A = STRIPS_ALL[v]
        has = A.any(axis=(1, 2))
        if has.sum() < 50:
            continue
        cl_ids = np.unique(CLIP[has])
        meds = {c: np.median(A[CLIP == c], axis=0).astype(np.float32) for c in cl_ids}
        H, W = A.shape[1:]
        mx, my = 24, 5
        ref_v = np.median(np.stack([meds[c] for c in cl_ids[:: max(1, len(cl_ids) // 600)]]), axis=0)
        shifts_c = {}
        for _ in range(2):
            tmpl_ = ref_v[my:H - my, mx:W - mx]
            for c in cl_ids:
                img = cv2.copyMakeBorder(meds[c], my, my, mx, mx, cv2.BORDER_REPLICATE)
                res = cv2.matchTemplate(img, tmpl_, cv2.TM_CCOEFF_NORMED)
                _, _, _, (bx, by) = cv2.minMaxLoc(res)
                shifts_c[c] = (bx - 2 * mx, by - 2 * my)          # how far the clip sits from the reference
            al = [np.roll(np.roll(meds[c], -shifts_c[c][1], 0), -shifts_c[c][0], 1)
                  for c in cl_ids[:: max(1, len(cl_ids) // 600)]]
            ref_v = np.median(np.stack(al), axis=0)
        for c in cl_ids:
            dx, dy = shifts_c[c]
            if abs(dx) < 4 and abs(dy) < 3:                      # small differences are noise, not a move
                continue
            n_moved += 1
            M = np.float32([[1, 0, -dx], [0, 1, -dy]])
            idx_c = np.where(CLIP == c)[0]
            A[idx_c] = np.stack([cv2.warpAffine(a, M, (W, H), borderMode=cv2.BORDER_REPLICATE) for a in A[idx_c]])
    if os.environ.get("S4_DEBUG"):
        print(f"    strips lined up: {n_moved} clips moved")
        if STRIPS_ALL["top"].any():
            sx = np.array([shifts_c[c][0] for c in shifts_c]); sy = np.array([shifts_c[c][1] for c in shifts_c])
            print("    shift x counts", dict(zip(*np.unique(sx, return_counts=True))), "y", dict(zip(*np.unique(sy, return_counts=True))))
    del S_l
    tz = datetime.fromisoformat(sessions[0]["clips"][0]["start_local"]).tzinfo
    notes = []

    # ---------------- where the wheels are, and which camera view shows the counter in each session.
    # The strip is straightened from the counter window, so the wheels sit at the same place in the strip in
    # every session: their positions are measured once per view from the clearest sessions.
    def zn(a):
        a = a.astype(np.float32)
        return (a - a.mean()) / (a.std() + 1e-3)

    lay, ref_strip = {}, {}
    sess_med = {}
    for v in STRIPS_ALL:
        cands = []
        for si in np.unique(SESS):
            m = (SESS == si) & STRIPS_ALL[v].any(axis=(1, 2))
            if m.sum() < 5:
                continue
            st = STRIPS_ALL[v][m][:: max(1, int(m.sum()) // 400)]
            sess_med[(v, si)] = zn(np.median(st.astype(np.float32), axis=0))
            L_ = strip_layout(st, wheels, n_white)
            cands.append((si, L_, int(m.sum())))
        if not cands:
            continue
        top_con = np.percentile([c[1][5] for c in cands], 90)       # contrast is judged against this footage's best
        good = [c for c in cands if c[1][5] >= max(3.0, 0.5 * top_con)]
        if not good:
            continue
        p_med = np.median([c[1][3] for c in good])
        c_med = np.median([c[1][2][0] for c in good])
        good = [c for c in good if abs(c[1][3] - p_med) < 1.5 and abs(c[1][2][0] - c_med) < 5]
        if not good:
            continue
        w8 = np.array([c[2] for c in good], float)
        cen = np.average(np.array([c[1][2] for c in good]), axis=0, weights=w8)
        pitch = float(np.average([c[1][3] for c in good], weights=w8))
        r0 = int(round(np.median([c[1][0] for c in good])))
        r1 = int(round(np.median([c[1][1] for c in good])))
        lay[v] = (r0, r1, cen, pitch, True)
        if os.environ.get('S4_DEBUG'):
            print(f'    layout {v}: rows {r0}-{r1} centres {np.round(cen, 1).tolist()}')
        ref_strip[v] = np.mean([sess_med[(v, c[0])] for c in good], axis=0)
    if not lay:
        sys.exit("The counter's digits could not be found in either camera view. Nothing written.")
    views_of = {}
    for si in np.unique(SESS):
        scores = {v: float(np.mean(sess_med[(v, si)] * ref_strip[v])) for v in lay if (v, si) in sess_med}
        ok = sorted([v for v, sc in scores.items() if sc >= 0.7], key=lambda v: -scores[v])
        if ok:
            views_of[si] = tuple(ok)
        else:
            read_problems.append((f"camera session {sessions[si]['key']}",
                                  f"counter not visible in either view ({int(np.sum(SESS == si))} pictures, similarity "
                                  f"{max(scores.values()) if scores else 0:.2f}); treated as a gap"))
    # use a camera view only if it shows the counter in (nearly) every session: a view that comes and goes splits
    # the footage into short pieces with different pictures, which are much harder to learn. A view that only
    # appears in some sessions is still used where the main view does not show the counter.
    if views_of:
        n_ok = {v: sum(v in vs for vs in views_of.values()) for v in lay}
        main_v = max(n_ok, key=n_ok.get)
        steady = {v for v in lay if n_ok[v] >= 0.9 * n_ok[main_v]}
        for si, vs in list(views_of.items()):
            keep_v = tuple(v for v in vs if v in steady)
            views_of[si] = keep_v if keep_v else vs[:1]
    for v in lay:
        used = sum(v in vs for vs in views_of.values())
        print(f"  {v} view: wheel spacing {lay[v][3]:.1f} px, shows the counter in {used} of {len(np.unique(SESS))} sessions")
    keep = np.array([si in views_of for si in SESS])
    T, SESS = T[keep], SESS[keep]
    VS = [views_of[si] for si in SESS]
    N = len(T)
    if N < 50:
        sys.exit("Too little usable counter footage. Nothing written.")
    STRIPV, POSV = {}, {}
    for v in lay:
        m = np.array([v in vs for vs in VS])
        STRIPV[v] = STRIPS_ALL[v][keep][m]
        POSV[v] = np.full(N, -1)
        POSV[v][np.where(m)[0]] = np.arange(int(m.sum()))
    first_v = np.array([vs[0] for vs in VS])
    STRIP = np.zeros((N, CH, wheels * CW), np.uint8)          # the best view, for brightness and the QC picture
    for v in lay:
        m = first_v == v
        STRIP[m] = STRIPV[v][POSV[v][m]]
    del STRIPS_ALL
    T = np.asarray(T, float)
    used_views = [v for v in lay if np.any(POSV[v] >= 0)]
    dbg = bool(os.environ.get("S4_DEBUG"))

    # ---------------- digit pictures of every white wheel, per camera view
    CELLS = {v: [CR.cells(STRIPV[v], lay[v], w) for w in range(n_white)] for v in used_views}

    # ---------------- digit shapes: the meter model's library, else made from the known readings
    lib_path = HERE / "refs" / f"{METER}_digits.npz"
    tm0 = CR.load_library(lib_path)
    if tm0:
        lib_note = f"digit shapes from {lib_path.name}, adapted to this footage"
    else:
        by_d = {d: [] for d in range(10)}
        for ts, val, src in list(anchors) + list(checks):
            cnt = int(np.floor(val / cuft_per_count + 1e-6))
            sel = np.where(np.abs(T - datetime.fromisoformat(ts).timestamp()) <= 60)[0]
            for v in used_views:
                sv = sel[POSV[v][sel] >= 0]
                for w in range(n_white):
                    by_d[(cnt // 10 ** (n_white - 1 - w)) % 10].append(CR.win(CELLS[v][w], CR.CEN, POSV[v][sv]))
        by_d = {d: np.concatenate(x) for d, x in by_d.items() if x and sum(len(y) for y in x)}
        if len(by_d) < 10:
            sys.exit(f"No digit library ({lib_path}) and the known readings in the settings file do not show all ten "
                     f"digits ({sorted(by_d)} seen). Add readings written down from the video to the settings file. "
                     f"Nothing written.")
        tm0 = CR.make_tmpl(by_d, K=2)
        lib_note = "digit shapes made from the known readings in the settings file, adapted to this footage"
    tm = {v: tm0 for v in used_views}

    # ---------------- the whole number, decoded from all pictures together
    nw = min(3, n_white)                                       # wheels decoded together (the rest never move far)
    frame_dt = float(np.median(np.diff(T))) if N > 1 else STRIP_EVERY_S
    max_counts_s = max_rate / cuft_per_count / 60.0
    dwell = max(1, int(0.9 * (1.0 / max_counts_s) / frame_dt))   # pictures between two counts at maximum flow
    prior = {}
    for ts, val, src in anchors:
        ta = datetime.fromisoformat(ts).timestamp()
        j = int(np.argmin(np.abs(T - ta)))
        if abs(T[j] - ta) <= 600:
            cnt = int(np.floor(val / cuft_per_count + 1e-6))
            tol = int(np.ceil(max_counts_s * abs(T[j] - ta))) + 1
            p_ = np.full(10 ** nw, -1e4, np.float32)             # a known reading is not up for debate
            for k in range(-tol, tol + 1):
                p_[(cnt + k) % 10 ** nw] = 0.0
            prior[j] = p_

    def wheel_ll(w, sc_by_view):
        l = np.zeros((N, 10), np.float32)
        for v in used_views:
            m = POSV[v] >= 0
            l[m] += CR.loglik(sc_by_view[v][w])
        return l

    EM_ITERS = 2
    for it in range(EM_ITERS + 1):
        SC, AG = {}, {}
        for v in used_views:
            SC[v], AG[v] = [], []
            for w in range(n_white):
                s_, a_ = CR.scores(CELLS[v][w], tm[v])
                SC[v].append(s_)
                AG[v].append(a_)
        if it == 0:
            SC0 = {v: [x.copy() for x in SC[v]] for v in used_views}   # the library's own view, for the check below
        L = [wheel_ll(w, SC) for w in range(n_white - nw, n_white)]
        path, moves = CR.decode(L, T, nw, dwell, max_counts_s, prior=prior)
        rel = path[0] + moves                                   # count, up to a whole multiple of 10**nw
        # the digits of the wheels above: from a known reading, else the best match over the whole footage
        upper_ll = [wheel_ll(w, SC) for w in range(n_white - nw)]
        n_up = 10 ** (n_white - nw)
        how_up = None
        for ts, val, src in anchors:
            ta = datetime.fromisoformat(ts).timestamp()
            j = int(np.argmin(np.abs(T - ta)))
            if abs(T[j] - ta) <= 600:
                cnt = int(np.floor(val / cuft_per_count + 1e-6))
                U = int(round((cnt - rel[j]) / 10 ** nw))
                how_up = f"from the known reading at {ts[:16].replace('T', ' ')}"
                break
        tot = np.zeros(n_up)
        for u_ in range(n_up):
            full = u_ * 10 ** nw + rel
            for i_w, w in enumerate(range(n_white - nw)):
                dgt = (full // 10 ** (n_white - 1 - w)) % 10
                tot[u_] += upper_ll[i_w][np.arange(N), dgt].sum()
        o = np.argsort(tot)[::-1]
        if how_up is None:
            U = int(o[0])
            margin_up = (tot[o[0]] - tot[o[1]]) / max(N, 1)
            how_up = f"read from the pictures (match margin {margin_up:.2f} per picture" + \
                     ("; CHECK: add one known reading to the settings file)" if margin_up < 0.5 else ")")
        count = U * 10 ** nw + rel
        if it == EM_ITERS:
            break
        # adapt the digit shapes to this footage, from the pictures as decoded
        for v in used_views:
            idx_v = np.where(POSV[v] >= 0)[0]
            by_d = {d: [] for d in range(10)}
            for w in range(n_white):
                dw = (count[idx_v] // 10 ** (n_white - 1 - w)) % 10
                for d in range(10):
                    m = idx_v[dw == d]
                    if not len(m):
                        continue
                    ks = AG[v][w][POSV[v][m], d]
                    for k in np.unique(ks):
                        by_d[d].append(CR.win(CELLS[v][w], int(k), POSV[v][m[ks == k]]))
            new = CR.make_tmpl({d: np.concatenate(x) for d, x in by_d.items() if x}, K=4)
            for d in range(10):                                 # the library's shapes stay available as well:
                if d in tm0:                                    # a digit seen only briefly here (or only at
                    new[d] = np.concatenate([new[d], tm0[d]]) if d in new else tm0[d]   # night) is still known

            tm[v] = new

    if args.save_library:
        main_v = max(used_views, key=lambda v: int(np.sum(POSV[v] >= 0)))
        keep = {}
        for d in range(10):                                     # this footage's shapes plus the library's, so a
            parts = [x for x in (tm[main_v].get(d), tm0.get(d)) if x is not None]   # library grows with each use
            if parts:
                keep[d] = np.unique(np.concatenate(parts), axis=0)
        CR.save_library(args.save_library, keep)
        print(f"Digit library saved: {args.save_library}")

    # ---------------- how well the pictures agree with the decoded reading (per wheel, daylight and dark)
    agree_lines = []
    bright = STRIP.reshape(N, -1).mean(axis=1)
    dark = bright < 0.5 * (np.percentile(bright, 10) + np.percentile(bright, 90))
    low_votes = np.zeros(N, int)
    weak_wheels = []
    lib_disagree = []
    for w in range(n_white):
        first = np.full(N, -1)
        for v in used_views:
            m = (POSV[v] >= 0) & (first < 0)
            first[m] = SC[v][w][POSV[v][m]].argmax(1)
        dgt = (count // 10 ** (n_white - 1 - w)) % 10
        ok = first == dgt
        parts = []
        for name, m in (("daylight", ~dark), ("dark", dark)):
            if m.sum() >= 50:
                parts.append(f"{name} {100 * ok[m].mean():.0f}%")
        agree_lines.append(f"wheel {w + 1}: " + ", ".join(parts))
        # independent check with the library's shapes (before adapting to this footage, which follows the reading)
        first0 = np.full(N, -1)
        for v in used_views:
            m = (POSV[v] >= 0) & (first0 < 0)
            first0[m] = SC0[v][w][POSV[v][m]].argmax(1)
        m_b = ~dark if (~dark).sum() >= 50 else np.ones(N, bool)
        if np.mean(first0[m_b] == dgt[m_b]) < 0.5 and not any(abs(T[j] - datetime.fromisoformat(ts).timestamp()) <= 600
                                                             for ts, _, _ in anchors for j in [int(np.argmin(np.abs(T - datetime.fromisoformat(ts).timestamp())))]):
            lib_disagree.append(w + 1)
        m_day = ~dark if (~dark).sum() >= 50 else np.ones(N, bool)
        if w >= n_white - nw and ok[m_day].mean() < 0.8:
            weak_wheels.append(w + 1)
        if w >= n_white - nw:
            # stretches of 30 minutes where this wheel mostly disagrees: flag
            win_ = max(1, min(N, int(1800 / frame_dt)))
            frac = np.convolve(ok.astype(float), np.ones(win_) / win_, "same")
            low_votes += frac < 0.4
    low_conf = low_votes >= nw          # every decoded wheel unclear for half an hour: the reading there is a guess
    # SEGMENTS: continuous stretches of video
    brk = np.concatenate([[True], np.diff(T) > SEGMENT_BREAK_S])
    seg_id = np.cumsum(brk) - 1
    nseg = int(seg_id[-1]) + 1

    # ---------------- the first decimal wheel (where it can be read) times the reading within each count
    ch = np.where(np.diff(count) > 0)[0] + 1
    tenths = {}
    n_iv = 0
    if n_white < wheels:
        main_v = max(used_views, key=lambda v: int(np.sum(POSV[v] >= 0)))
        on_v = np.where(POSV[main_v] >= 0)[0]
        Cd = CR.cells(STRIPV[main_v], lay[main_v], n_white)
        loc = np.full(N, -1)
        loc[on_v] = np.arange(len(on_v))
        ivs = []
        for a, b in zip(ch[:-1], ch[1:]):
            if count[b] - count[a] == 1 and b - a >= 12 and np.all(np.diff(T[a:b + 1]) <= 30) and \
                    np.all(loc[a:b + 1] >= 0):
                ivs.append((a, b))
        n_iv = len(ivs)
        if ivs:
            # work in the main view's own picture numbers (consecutive here)
            sub = {(int(loc[a]), int(loc[b - 1]) + 1): (a, b) for a, b in ivs}
            got = CR.tenths_within_counts(Cd, T[on_v], count[on_v], list(sub))
            tenths = {sub[k]: v for k, v in got.items()}
    notes.append(f"wheel {n_white + 1} ({cuft_per_count / 10:g} cu ft per digit) times the reading within the count in "
                 f"{len(tenths)} of {n_iv} counts (where it can be read clearly, mostly daylight)"
                 if n_white < wheels else "no decimal wheel")

    # ---------------- 1 second series: the reading passes count n at the moment the units wheel turns to n
    reading_pts_t, reading_pts_v = [], []
    for (a, b), ts_ in tenths.items():
        for k_, t_ in enumerate(ts_, 1):
            reading_pts_t.append(t_)
            reading_pts_v.append((count[a] + k_ / 10.0) * cuft_per_count)
    for i in ch:
        steps = int(count[i] - count[i - 1])
        if steps == 1 and T[i] - T[i - 1] <= SEGMENT_BREAK_S:
            reading_pts_t.append(0.5 * (T[i - 1] + T[i]))
            reading_pts_v.append(count[i] * cuft_per_count)
        else:                                                   # across a gap: spread evenly over the gap
            for s_ in range(1, steps + 1):
                reading_pts_t.append(T[i - 1] + (T[i] - T[i - 1]) * s_ / (steps + 1))
                reading_pts_v.append((count[i - 1] + s_) * cuft_per_count)
    t_first, t_last = int(np.ceil(T[0])), int(np.floor(T[-1]))
    grid = np.arange(t_first, t_last + 1, dtype=float)
    if len(reading_pts_t) >= 2:
        o_ = np.argsort(reading_pts_t, kind="stable")
        pt = np.array(reading_pts_t)[o_]
        pv = np.array(reading_pts_v, float)[o_]
        r0_ = (pv[1] - pv[0]) / max(pt[1] - pt[0], 1)
        r1_ = (pv[-1] - pv[-2]) / max(pt[-1] - pt[-2], 1)
        v_start = max(count[0] * cuft_per_count, pv[0] - r0_ * (pt[0] - T[0]))
        v_end = min((count[-1] + 1) * cuft_per_count - 1e-3, pv[-1] + r1_ * (T[-1] - pt[-1]))
        pt = np.concatenate([[T[0]], pt, [T[-1]]])
        pv = np.concatenate([[v_start], pv, [v_end]])
        reading = np.interp(grid, pt, np.maximum.accumulate(pv))
    else:
        reading = np.full(len(grid), count[0] * cuft_per_count)
    gap_rows = []
    for k in range(1, nseg):
        a = T[np.where(seg_id == k - 1)[0][-1]]
        b = T[np.where(seg_id == k)[0][0]]
        used = float(np.interp(b, grid, reading) - np.interp(a, grid, reading))
        gap_rows.append((a, b, b - a, used, "read on both sides (whole number before and after the gap)"))
    notes.append(lib_note)
    notes.append(f"wheels {n_white - nw + 1} to {n_white} decoded together as one number (it never goes down, and "
                 f"stays at least {dwell} pictures ({dwell * frame_dt:.0f} s) on each count, from the maximum flow of "
                 f"{max_rate:g} cu ft/min); wheels 1 to {n_white - nw}: {how_up}")
    notes.append("pictures that show the decoded digit (best match): " + "; ".join(agree_lines))
    if low_conf.any():
        runs = np.where(np.diff(np.concatenate([[0], low_conf.astype(int), [0]])))[0].reshape(-1, 2)
        for a, b in runs:
            notes.append(f"CHECK {datetime.fromtimestamp(T[a], tz):%d %b %H:%M} to "
                         f"{datetime.fromtimestamp(T[b - 1], tz):%d %b %H:%M}: most pictures do not clearly show the "
                         f"decoded digits")
    if dbg:
        print("\n".join(notes))
    R_strip = count.astype(float)
    reg_label_of = lambda j: ("dark" if dark[j] else "daylight") + " | " + "+".join(VS[j])  # noqa: E731
    gseg = seg_id[np.clip(np.searchsorted(T, grid, side="right") - 1, 0, N - 1)]
    in_gap = np.zeros(len(grid), bool)
    for a, b, gs, *_ in gap_rows:
        in_gap |= (grid > a) & (grid < b)
    quality = np.where(in_gap, "gap", np.where(np.interp(grid, T, low_conf.astype(float)) > 0.5, "check", "video"))
    V = reading - reading[0]
    h = 150                                                  # flow over 5 minutes
    flow = np.full(len(grid), np.nan)
    if len(grid) > 2 * h:
        ok_w = ~in_gap[2 * h:] & ~in_gap[:-2 * h]
        flow[h:-h] = np.where(ok_w, (V[2 * h:] - V[:-2 * h]) / (2 * h) * 60.0, np.nan)
    per_s = np.concatenate([[0.0], np.diff(V)])
    times = [datetime.fromtimestamp(float(s), tz) for s in grid]
    counts_shown = np.floor(reading / cuft_per_count + 1e-9)

    # ---------------- outputs
    with open(out / f"{PREFIX}_readings_1s.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["time_local", "time_utc", "meter_reading_cuft", "counter_shown", "gas_used_this_second_cuft",
                     "flow_cuft_per_min", "quality", "segment"])
        for i in range(len(grid)):
            tt = times[i]
            wr.writerow([tt.isoformat(timespec="seconds"), tt.astimezone(timezone.utc).isoformat(timespec="seconds"),
                         f"{reading[i]:.1f}", f"{counts_shown[i]:.0f}",
                         f"{per_s[i]:.3f}" if quality[i] != "gap" else "",
                         "" if np.isnan(flow[i]) else f"{flow[i]:.2f}", quality[i], gseg[i]])
    with open(out / f"{PREFIX}_gaps.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["gap_start_local", "gap_end_local", "minutes", "gas_used_across_gap_cuft", "method"])
        for a, b, gs, g, how in gap_rows:
            wr.writerow([datetime.fromtimestamp(a, tz).isoformat(timespec="seconds"),
                         datetime.fromtimestamp(b, tz).isoformat(timespec="seconds"), f"{gs / 60:.1f}", f"{g:.1f}", how])
    day_key = np.array([t.strftime("%Y-%m-%d") for t in times])
    hour_key = np.array([t.strftime("%Y-%m-%d %H:00") for t in times])
    with open(out / f"{PREFIX}_daily_summary.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["date", "hours_covered", "video_percent", "gap_minutes", "gas_used_cuft",
                     "mean_flow_cuft_per_min", "reading_start", "reading_end"])
        for d in sorted(set(day_key)):
            m = np.where(day_key == d)[0]
            used = reading[m[-1]] - reading[m[0]]
            wr.writerow([d, f"{len(m) / 3600:.2f}", f"{100 * np.mean(quality[m] == 'video'):.1f}",
                         f"{np.sum(quality[m] == 'gap') / 60:.0f}", f"{used:.1f}", f"{used / max(len(m) / 60, 1):.2f}",
                         f"{reading[m[0]]:.1f}", f"{reading[m[-1]]:.1f}"])
    with open(out / f"{PREFIX}_hourly.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["hour_local", "gas_used_cuft", "video_percent"])
        for hk in sorted(set(hour_key)):
            m = np.where(hour_key == hk)[0]
            wr.writerow([hk, f"{reading[m[-1]] - reading[m[0]]:.1f}", f"{100 * np.mean(quality[m] == 'video'):.0f}"])
    with open(out / "read_problems.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["file", "problem"])
        wr.writerows(read_problems)

    chk_lines = []
    for ts, val, src in list(anchors) + list(checks):
        tc = datetime.fromisoformat(ts).timestamp()
        if t_first <= tc <= t_last:
            got = float(np.interp(tc, grid, reading))
            chk_lines.append(f"  {ts[:19].replace('T', ' ')}: {got:,.1f} vs {val:,.1f} ({src}), "
                             f"difference {got - val:+.1f} cu ft")
        else:
            chk_lines.append(f"  {ts[:19].replace('T', ' ')}: outside this footage")
    lines = [
        f"NCL counter meter, {times[0]:%Y-%m-%d %H:%M:%S} to {times[-1]:%Y-%m-%d %H:%M:%S}",
        f"Settings: {cfg_all['_file']}",
        *([f"WARNING: wheel(s) {', '.join(map(str, weak_wheels))} often do not look like the digits read (see "
           f"'pictures that show the decoded digit' below). Check qc_counter.jpg before using these numbers."]
          if weak_wheels else []),
        *([f"WARNING: for wheel(s) {', '.join(map(str, lib_disagree))} the stored digit shapes mostly suggest other "
           f"digits than the ones read. Add one known reading (from the video or a photo) to the settings file."]
          if lib_disagree else []),
        f"Sessions: {len(sessions)}; stretches of video: {nseg}; gaps: {len(gap_rows)}; counter pictures: {N}",
        f"Counter: {wheels} wheels ({decimals} decimal); 1 count = {cuft_per_count:g} cu ft",
        "Reading:", *[f"  {n_}" for n_ in notes],
        f"Resolution: whole counts ({cuft_per_count:g} cu ft), and {cuft_per_count / 10:g} cu ft where the decimal wheel is "
        f"read (see above); the 1 second series passes each step at the moment the wheel turns (timed to about "
        f"{frame_dt / 2:g} s) and is a straight line between steps",
        f"Gas used over the period: {reading[-1] - reading[0]:,.1f} cu ft",
        f"Meter reading: {reading[0]:,.1f} at start, {reading[-1]:,.1f} at end",
        f"1 s rows: {len(grid)}; video {np.sum(quality == 'video')}, gap {np.sum(quality == 'gap')}",
        "Known readings (compared, not forced):", *chk_lines,
        "Gaps:", *[f"  {datetime.fromtimestamp(a, tz):%m-%d %H:%M:%S} to {datetime.fromtimestamp(b, tz):%m-%d %H:%M:%S} "
                   f"({gs / 60:.1f} min): {g:.1f} cu ft, {how}" for a, b, gs, g, how in gap_rows],
        f"Clips that could not be read in this stage: {len(read_problems)}"
        + (" (listed in read_problems.csv)" if read_problems else ""),
    ]
    (out / f"{PREFIX}_summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))

    readme = f"""NCL GAS METER (number wheel counter): 1 SECOND READINGS FROM VIDEO
{times[0]:%d %B %Y %H:%M} to {times[-1]:%d %B %Y %H:%M} (New York time)

FILES
  {PREFIX}_readings_1s.csv    one row per second ({len(grid):,} rows)
  {PREFIX}_daily_summary.csv  one row per day
  {PREFIX}_hourly.csv         gas used per hour
  {PREFIX}_gaps.csv           every stretch without usable video, and the gas used across it
  plots/                    overview and one plot per day

COLUMNS IN {PREFIX}_readings_1s.csv
  time_local                 New York local time
  time_utc                   the same moment in UTC
  meter_reading_cuft         the meter's reading in cubic feet (counter x {cuft_per_count:g})
  counter_shown              the whole number on the white wheels at that second
  gas_used_this_second_cuft  change since the previous second
  flow_cuft_per_min          flow over a 5 minute window (blank across gaps)
  quality                    video = read from the video; check = the pictures there do not clearly show the
                             digits (see the summary); gap = no usable video (see {PREFIX}_gaps.csv)
  segment                    number of the continuous stretch of video

HOW IT WAS MEASURED
  The counter is read from the video every {STRIP_EVERY_S:g} seconds. Every white wheel is compared with the
  counter's digit shapes (adapted to this footage, daylight and infrared), and the whole number is decoded from all
  pictures together under the meter's rules: it never goes down, goes up one count ({cuft_per_count:g} cu ft) at a
  time, and never faster than the meter's maximum flow. The reading passes each count at the moment the units wheel
  turns and is a straight line between counts, so any second is within one count of the counter. Use flow over
  30 minutes or longer: at low flow a count takes several minutes. Across gaps in the video the counter is read on
  both sides. Known readings marked "check" are only compared, never forced.

CHECKS AGAINST KNOWN READINGS
""" + "\n".join(chk_lines) + "\n"
    (out / f"README_{PREFIX}_data.txt").write_text(readme)

    # ---------------- plots and the QC picture
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        tt = np.array(times)
        for name, m in [("overview", np.ones(len(grid), bool))] + [(f"day_{d}", day_key == d) for d in sorted(set(day_key))]:
            fig, ax = plt.subplots(2, 1, figsize=(14, 6.5), sharex=True)
            ax[0].plot(tt[m], reading[m], lw=1, color="#1f4e79")
            ax[0].set_ylabel("meter reading (cu ft)")
            ax[1].plot(tt[m], flow[m], lw=0.8, color="#b5413a")
            ax[1].set_ylabel("flow (cu ft/min)")
            for a, b, *_ in gap_rows:
                ax[1].axvspan(datetime.fromtimestamp(a, tz), datetime.fromtimestamp(b, tz), color="0.85", lw=0)
            fig.suptitle(f"NCL meter {'' if name == 'overview' else name[4:]}: {reading[m][-1] - reading[m][0]:,.0f} cu ft")
            fig.tight_layout()
            fig.savefig(out / "plots" / f"{name}.png", dpi=105)
            plt.close(fig)
    except Exception as exc:
        print(f"plots skipped: {exc}")
    pick = np.linspace(0, N - 1, min(48, N)).astype(int)
    tiles = []
    for j in pick:
        img = cv2.cvtColor(cv2.resize(STRIP[j], None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC), cv2.COLOR_GRAY2BGR)
        tile = np.full((img.shape[0] + 26, img.shape[1], 3), 255, np.uint8)
        tile[26:] = img
        label = f"{datetime.fromtimestamp(T[j], tz):%d %H:%M:%S}  read {R_strip[j]:,.0f}  ({reg_label_of(j)})"
        cv2.putText(tile, label, (4, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (150, 40, 0), 1, cv2.LINE_AA)
        tiles.append(tile)
    cols = 4
    while len(tiles) % cols:
        tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(str(out / "qc_counter.jpg"),
                np.vstack([np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)]),
                [cv2.IMWRITE_JPEG_QUALITY, 88])
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()

"""
Shipping dial meter: shared reading functions used by stage3_shipping.py (per clip analysis of the dials,
pointer angles from ray profiles, unwrapping into turns, firings, per turn correction).

Per clip: decode the meter area of both camera views, find the small camera drift against the session's
reference image and every dial hub, sample the "FIVE FEET" test dial along rays from its hub in 720 directions
(every frame) and the slow dials once per clip, and cache the result.
"""
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clipsource as CS  # noqa: E402

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo("America/New_York")
VIEW_H = 1296
ANG = np.arange(0, 360, 0.5)                 # sampled pointer directions, clockwise from 12 o'clock
TEST_RADII = (0.45, 0.85)                    # test dial: beyond the hub disc, inside the rim
REG_RADII = (0.40, 0.80)
QC_EVERY_S = 20                              # keep a small test dial crop every 20 s for the QC sheet


# ============================================================ geometry helpers

def clip_start(path):
    m = re.search(r"(\d{13})-(\d+)-[a-z]+$", CS.stem(str(path)))
    if not m:
        return None, None
    t0 = datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).astimezone(TZ) - timedelta(seconds=1)
    return t0, int(m.group(2)) / 1000.0


def ray_profile(g, c, up, R, radii, n=10):
    """Mean grey level along rays from the hub c, for each direction in ANG."""
    up = np.asarray(up, float)
    right = np.array([-up[1], up[0]])
    th = np.deg2rad(ANG)[:, None]
    rr = np.linspace(radii[0], radii[1], n)[None, :] * R
    d = np.cos(th)[..., None] * up + np.sin(th)[..., None] * right
    pts = np.asarray(c, float) + rr[..., None] * d
    s = cv2.remap(g, pts[..., 0].astype(np.float32), pts[..., 1].astype(np.float32), cv2.INTER_LINEAR)
    return s.mean(1)


def find_hub(g, c0, R):
    """Centre of the dark hub disc near c0 (the needle is removed by a morphological opening)."""
    w = int(R * 0.75)
    x, y = int(round(c0[0])), int(round(c0[1]))
    if y - w < 0 or x - w < 0 or y + w + 1 > g.shape[0] or x + w + 1 > g.shape[1]:
        return np.asarray(c0, float), False
    patch = cv2.GaussianBlur(g[y - w:y + w + 1, x - w:x + w + 1].astype(np.float32), (0, 0), 1.2)
    dark = (patch <= np.percentile(patch, 12)).astype(np.uint8)
    k = max(3, int(R * 0.28)) | 1
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n, _, stats, cent = cv2.connectedComponentsWithStats(dark)
    best = None
    for i in range(1, n):
        dist = math.hypot(cent[i][0] - w, cent[i][1] - w)
        area = stats[i, cv2.CC_STAT_AREA]
        if dist < R * 0.45 and area >= (0.15 * R) ** 2 * math.pi * 0.5:
            score = area - 3 * dist
            if best is None or score > best[0]:
                best = (score, cent[i][0], cent[i][1])
    if best is None:
        return np.asarray(c0, float), False
    return np.array([x - w + best[1], y - w + best[2]]), True


def pointer_from_dip(dip):
    """Pointer direction from a 'darkness above background' profile. Returns (angle, confidence, ambiguity)."""
    k = 3
    pad = np.concatenate([dip[-k:], dip, dip[:k]])
    sm = np.convolve(pad, np.ones(2 * k + 1) / (2 * k + 1), "same")[k:-k]
    i = int(np.argmax(sm))
    a, b, c = sm[i - 1], sm[i], sm[(i + 1) % len(sm)]
    den = a - 2 * b + c
    frac = 0.5 * (a - c) / den if den < 0 else 0.0
    ang = (ANG[i] + frac * (ANG[1] - ANG[0])) % 360
    med = np.median(sm)
    mad = np.median(np.abs(sm - med)) * 1.4826 + 1e-4
    conf = (sm[i] - med) / mad
    far = np.abs(((np.arange(len(sm)) - i + len(sm) // 2) % len(sm)) - len(sm) // 2) > 50   # > 25 deg away
    ambig = float((sm[far].max() - med) / max(sm[i] - med, 1e-6)) if far.any() else 0.0
    return float(ang), float(conf), ambig


def local_dip(p, half=180):
    """Darkness relative to a running circular median (used where no full-window background exists)."""
    pp = np.concatenate([p[-half:], p, p[:half]])
    from numpy.lib.stride_tricks import sliding_window_view
    bg = np.median(sliding_window_view(pp, 2 * half)[: len(p)], axis=1)
    return bg - p


def wrap180(x):
    return (np.asarray(x) + 180.0) % 360.0 - 180.0


# ============================================================ per clip work (parallel)

_REF = None


def load_reference(cfg):
    global _REF
    if _REF is None:
        img = cv2.imread(str(HERE / cfg["reference_image"]), cv2.IMREAD_GRAYSCALE)
        if img is None:
            raise RuntimeError(f"reference image not found: {HERE / cfg['reference_image']}")
        _REF = img
    return _REF


def crop_box(cfg, margin=90):
    """One box (full frame coordinates) covering the dials of both views, with room for drift."""
    pts, R = [], 0
    for view, off in (("top", 0), ("bottom", VIEW_H)):
        if view not in cfg["views"]:
            continue
        v = cfg["views"][view]
        R = max(R, v["radius"])
        pts += [(d["center"][0], d["center"][1] + off) for d in v["dials"]]
    pts = np.array(pts)
    x0, y0 = np.floor(pts.min(0) - 1.6 * R - margin).astype(int)
    x1, y1 = np.ceil(pts.max(0) + 1.6 * R + margin).astype(int)
    x0, y0 = max(x0, 0), max(y0, 0)
    w, h = (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2
    return int(x0), int(y0), int(w), int(h)


def decode_crop(path, box, fps):
    x0, y0, w, h = box
    with CS.ffmpeg_input(str(path)) as inp:
        cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", inp,
               "-vf", f"fps={fps},crop={w}:{h}:{x0}:{y0}", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        p = subprocess.run(cmd, capture_output=True, timeout=600)
    n = len(p.stdout) // (w * h)
    return np.frombuffer(p.stdout[: n * w * h], np.uint8).reshape(n, h, w), p.stderr.decode(errors="ignore")[-300:]


def analyse_clip(job):
    path, cfg, fps, cache_file = job
    path = str(path)
    t0, _ = clip_start(path)
    box = crop_box(cfg)
    frames, err = decode_crop(path, box, fps)
    out = {"path": path, "t0": t0.isoformat(), "n": len(frames), "error": err.strip()[:300]}
    if len(frames) < 3:
        np.savez_compressed(cache_file, meta=json.dumps(out))
        return out
    x0, y0, w, h = box
    med = np.median(frames[np.linspace(0, len(frames) - 1, min(15, len(frames))).astype(int)], axis=0).astype(np.float32)
    ref = load_reference(cfg).astype(np.float32)
    ref_crop = ref[y0:y0 + h, x0:x0 + w]

    test_id = cfg["test_dial"]
    views = {}
    for view, off in (("top", 0), ("bottom", VIEW_H)):
        if view not in cfg["views"]:              # this view does not show the meter in this session
            views[view] = {"prof": np.zeros((0, len(ANG)), np.float16), "reg": np.zeros(0, np.float32),
                           "hub_ok": np.zeros(0, bool), "shift": np.zeros(2), "qc": None, "R": 0}
            continue
        v = cfg["views"][view]
        R = v["radius"]
        hubs = np.array([[d["center"][0] - x0, d["center"][1] + off - y0] for d in v["dials"]], float)
        # small camera drift of this view: phase correlation on the meter area
        lo = np.maximum(hubs.min(0) - 2 * R, 0).astype(int)
        hi = (hubs.max(0) + 2 * R).astype(int)
        a = ref_crop[lo[1]:hi[1], lo[0]:hi[0]]
        b = med[lo[1]:hi[1], lo[0]:hi[0]]
        win = cv2.createHanningWindow((a.shape[1], a.shape[0]), cv2.CV_32F)
        (dx, dy), resp = cv2.phaseCorrelate(a, b, win)
        shift = np.array([dx, dy]) if abs(dx) < 2 * R and abs(dy) < 2 * R else np.zeros(2)
        found, ok = [], []
        for hub in hubs + shift:
            c, good = find_hub(med, hub, R)
            if np.linalg.norm(c - hub) > 0.35 * R:
                c, good = hub, False
            found.append(c)
            ok.append(good)
        found = np.array(found)
        ids = [d["id"] for d in v["dials"]]
        ti = ids.index(test_id)
        prof = np.stack([ray_profile(f.astype(np.float32), found[ti], v["up"], R, TEST_RADII) for f in frames])
        reg = np.stack([ray_profile(med, found[i], v["up"], R, REG_RADII) for i in range(len(ids))])
        step = max(1, int(round(QC_EVERY_S * fps)))
        cx, cy = found[ti].astype(int)
        r = int(R * 1.3)
        qc = np.stack([f[cy - r:cy + r, cx - r:cx + r] for f in frames[::step]]) if cy - r >= 0 and cx - r >= 0 else None
        views[view] = {"prof": prof.astype(np.float16), "reg": reg.astype(np.float32), "hubs": found,
                       "hub_ok": np.array(ok), "shift": shift, "shift_resp": resp, "qc": qc, "ids": ids,
                       "R": R, "up": np.array(v["up"])}
    out.update({"shift_top": views["top"]["shift"].round(2).tolist(),
                "shift_bottom": views["bottom"]["shift"].round(2).tolist(),
                "hubs_found": int(views["top"]["hub_ok"].sum() + views["bottom"]["hub_ok"].sum())})
    np.savez_compressed(
        cache_file, meta=json.dumps(out),
        times=np.arange(len(frames)) / fps,
        prof_top=views["top"]["prof"], prof_bottom=views["bottom"]["prof"],
        reg_top=views["top"]["reg"], reg_bottom=views["bottom"]["reg"],
        qc_top=views["top"]["qc"] if views["top"]["qc"] is not None else np.zeros(0),
        qc_bottom=views["bottom"]["qc"] if views["bottom"]["qc"] is not None else np.zeros(0),
        qc_every=QC_EVERY_S, R_top=views["top"]["R"], R_bottom=views["bottom"]["R"])
    return out


# ============================================================ time series

def pava(y, w):
    """Weighted isotonic (non decreasing) regression, pool adjacent violators."""
    vals, wts, cnt = [], [], []
    for yi, wi in zip(y, w):
        vals.append(yi); wts.append(wi); cnt.append(1)
        while len(vals) > 1 and vals[-2] > vals[-1]:
            v2, w2, c2 = vals.pop(), wts.pop(), cnt.pop()
            v1, w1, c1 = vals.pop(), wts.pop(), cnt.pop()
            wt = w1 + w2
            vals.append((v1 * w1 + v2 * w2) / wt); wts.append(wt); cnt.append(c1 + c2)
    return np.repeat(vals, cnt)


def unwrap_forward(t, a, conf, max_rate_deg_s=15.0, bridge_after_s=12.0):
    """Angles (deg, already oriented so the meter turns in + direction) to continuous degrees.
    Returns (cumulative degrees at accepted samples, accepted mask, list of bridged gaps)."""
    n = len(t)
    cum = np.full(n, np.nan)
    acc = np.zeros(n, bool)
    gaps = []
    if n == 0:
        return cum, acc, gaps
    last = 0
    cum[0], acc[0] = 0.0, True
    for k in range(1, n):
        dt = t[k] - t[last]
        w = float(wrap180(a[k] - a[last]))
        if dt <= bridge_after_s:
            if -20.0 <= w <= min(170.0, max_rate_deg_s * dt + 15.0):
                cum[k] = cum[last] + w
                acc[k] = True
                last = k
            continue
        # gap: how many whole turns happened? use the rate just before and just after the gap
        before = (t > t[last] - 15) & (t <= t[last]) & acc
        rb = 0.0
        if before.sum() >= 2:
            tb = t[before]; cb = cum[before]
            rb = max(0.0, (cb[-1] - cb[0]) / max(tb[-1] - tb[0], 1e-6))
        nxt = np.arange(k, min(n, k + 40))
        ra = 0.0
        if len(nxt) >= 4:
            steps = wrap180(np.diff(a[nxt]))
            dts = np.diff(t[nxt])
            good = (np.abs(steps) < 60) & (dts > 0)
            if good.any():
                ra = max(0.0, float(np.sum(steps[good]) / np.sum(dts[good])))
        expected = 0.5 * (rb + ra) * dt
        # total movement across the gap = w + 360 * turns, with w in (-180, 180]. A small negative w
        # (pointer back where it was, plus noise) must stay small; it is NOT almost a full turn.
        best = None
        for turns in range(0, int(expected // 360) + 3):
            total = w + 360 * turns
            if total < -20.0:
                continue
            miss = abs(expected - total)
            if best is None or miss < best[1]:
                best = (turns, miss, total)
        turns, miss, total = best
        cum[k] = cum[last] + total
        acc[k] = True
        gaps.append({"from": t[last], "to": t[k], "seconds": dt, "moved_deg": total,
                     "expected_deg": expected, "residual_deg": miss})
        last = k
    return cum, acc, gaps



def grid_volume(grid, tv, vol):
    V = np.interp(grid, tv, vol)
    V = V - V[0]
    flow = np.full(len(grid), np.nan)
    h = 5
    flow[h:-h] = (V[2 * h:] - V[:-2 * h]) / (2 * h) * 60.0
    return V, flow


def find_firings(V, flow):
    """Burner firings from the 1 s series: flow above 2 cu ft/min for 20 s or more (short dips merged),
    edges refined with a 3 s flow so they are not widened by the smoothing."""
    on = np.nan_to_num(flow) > 2.0
    f3 = np.zeros(len(V))
    f3[1:-1] = (V[2:] - V[:-2]) / 2.0 * 60.0
    firings, i = [], 0
    while i < len(on):
        if not on[i]:
            i += 1
            continue
        j2 = i
        while j2 + 1 < len(on) and (on[j2 + 1] or (j2 + 15 < len(on) and on[j2 + 1:j2 + 16].any())):
            j2 += 1
        e = j2
        if j2 - i >= 20:
            s = i
            while s > 0 and np.nan_to_num(flow[s - 1]) > 0.5:
                s -= 1
            while e + 1 < len(on) and np.nan_to_num(flow[e + 1]) > 0.5:
                e += 1
            a, b = s, e
            while a < b and f3[a] < 1.0:
                a += 1
            while b > a and f3[b] < 1.0:
                b -= 1
            a, b = max(a - 1, 0), min(b + 1, len(V) - 1)
            if firings and a <= firings[-1][1]:          # overlaps the previous one: merge
                firings[-1] = (firings[-1][0], max(b, firings[-1][1]))
            else:
                firings.append((a, b))
        i = max(j2, e) + 1
    return firings


def per_turn_correction(tv, cum_deg, ang_deg, firings, chunk_s=60.0):
    """Self calibration of reading errors that repeat every turn of the dial (hub a pixel off centre,
    slight perspective). During steady firings the true flow is smooth, so within each 60 s piece the
    cumulative angle is modelled as a straight line plus an error that depends only on where the needle
    points (1st and 2nd harmonic of the dial angle). Returns the 4 harmonic coefficients (degrees)."""
    chunks = []
    for s, e in firings:
        c = s + 25.0
        while c + chunk_s <= e - 10.0:
            chunks.append((c, c + chunk_s))
            c += chunk_s
    if len(chunks) < 5:
        return np.zeros(4), 0
    rows, ys = [], []
    nc = len(chunks)
    for ci, (a, b) in enumerate(chunks):
        m = (tv >= a) & (tv < b)
        th = np.deg2rad(ang_deg[m])
        X = np.zeros((m.sum(), 2 * nc + 4))
        X[:, 2 * ci] = 1.0
        X[:, 2 * ci + 1] = tv[m] - a
        X[:, 2 * nc:] = np.column_stack([np.cos(th), np.sin(th), np.cos(2 * th), np.sin(2 * th)])
        rows.append(X)
        ys.append(cum_deg[m])
    X = np.vstack(rows)
    coef = np.linalg.lstsq(X, np.concatenate(ys), rcond=None)[0]
    return coef[-4:], nc


def harmonic(h, ang_deg):
    th = np.deg2rad(ang_deg)
    return h[0] * np.cos(th) + h[1] * np.sin(th) + h[2] * np.cos(2 * th) + h[3] * np.sin(2 * th)


# ============================================================ main

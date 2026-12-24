"""
Stage 3 (Shipping dial meter): 1 second readings for the whole sampling period.

    python3 stage3_shipping.py ~/lamont/results --workers 8

Uses the Stage 1 clip lists (results/<camera>/clips.csv) and the Stage 2 meter positions
(results/stage2/marks.json). Every Shipping session that Stage 2 verified is read.

How it works
  1. Per clip (parallel, cached, resumable): decode the meter area at 2 frames per second, correct the
     small camera drift against the session's reference frame, find every dial hub, record the
     "FIVE FEET" test dial (5 cu ft per turn) along rays from its hub in both camera views, and record
     the slow dials once per clip.
  2. Pointer angles: per session and per 4 hour block (so day and night lighting are handled
     separately), build a pointer free background of the test dial from the frames themselves,
     subtract it and take the darkest direction as the pointer. The two camera views are combined.
  3. Continuous stretches ("segments", broken where there is no usable frame for more than 2 min):
     angles are unwrapped into turns, short blocked stretches are bridged from the flow on either side,
     a small reading error that repeats every turn is calibrated out per session, and the series is
     forced to move forward only.
  4. Gaps between segments (camera stopped, moved, files missing): the gas used across the gap is
     measured from the slow dials (the 1,000 and 10,000 cu ft per turn dials), about +/-10 to 20 cu ft when
     they are visible. Where they claim more gas than the burner can use (fog, glare), the gap is filled at the
     flow rate in the hour around it and marked CHECK.
  5. Everything is chained into one absolute meter reading, fitted to the known readings marked "anchor" in the
     settings file, then compared with the known readings marked "check". Without an anchor inside the footage
     the readings are gas used since the start.

Outputs in results/stage3/ (all times New York local, with a UTC column):
  shipping_readings_1s.csv   one row per second for the whole period
  shipping_daily_summary.csv gas used, coverage, firings per day
  shipping_hourly.csv        gas used per hour
  shipping_firings.csv       every burner firing
  shipping_gaps.csv          every gap between segments and the gas used across it
  shipping_summary.txt       totals, all checks, data quality
  plots/                     whole period overview and one plot per day
  qc_pointer.jpg             test dial crops with the detected pointer, across the week
  cache/                     per clip intermediate results (rerun reuses them)

Requires: ffmpeg on PATH; pip install opencv-python numpy matplotlib
"""
import argparse
import csv
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import window_readings as W  # noqa: E402
import settings as SETTINGS  # noqa: E402
import clipsource as CS  # noqa: E402
import perturb as PT  # noqa: E402

TZ = W.TZ
BLOCK_S = 4 * 3600          # background is rebuilt for every 4 hour block of a session
SEGMENT_BREAK_S = 120.0     # no usable frame for longer than this = new segment, joined by the slow dials
MAX_RATE_CUFT_MIN = 11.5    # replaced by max_flow_cuft_per_min from the settings file
ANCHORS, CHECKS = [], []    # filled from the settings file: [(time, reading, source)]


# ======================================================================== per clip (parallel)

_CUR_REF = None


def job_fn(job):
    """Run the window_readings per clip analysis with this clip's session reference frame."""
    global _CUR_REF
    if _CUR_REF != job[1]["reference_image"]:
        W._REF = None
        _CUR_REF = job[1]["reference_image"]
    return W.analyse_clip(job)


# ======================================================================== pointer angles (vectorised)

def batch_pointer(dip):
    """Vectorised version of window_readings.pointer_from_dip for many frames at once.
    dip: (n, 720). Returns angle, confidence, ambiguity arrays."""
    dip = np.asarray(dip, np.float32)
    n, m = dip.shape
    k = 3
    pad = np.concatenate([dip[:, -k:], dip, dip[:, :k]], axis=1)
    cs = np.cumsum(np.concatenate([np.zeros((n, 1), np.float32), pad], axis=1), axis=1, dtype=np.float64)
    sm = (cs[:, 2 * k + 1:] - cs[:, :-(2 * k + 1)]) / (2 * k + 1)
    i = np.argmax(sm, axis=1)
    r = np.arange(n)
    a, b, c = sm[r, (i - 1) % m], sm[r, i], sm[r, (i + 1) % m]
    den = a - 2 * b + c
    frac = np.where(den < 0, 0.5 * (a - c) / np.where(den < 0, den, -1), 0.0)
    ang = (W.ANG[i] + frac * (W.ANG[1] - W.ANG[0])) % 360
    med = np.median(sm, axis=1)
    mad = np.median(np.abs(sm - med[:, None]), axis=1) * 1.4826 + 1e-4
    conf = (b - med) / mad
    off = (np.arange(m)[None, :] - i[:, None]) % m
    near = (off <= 50) | (off >= m - 50)
    far_max = np.where(near, -np.inf, sm).max(axis=1)
    amb = (far_max - med) / np.maximum(b - med, 1e-6)
    return ang, conf, amb


def angles_for_block(P, min_conf):
    """Two pass pointer free background for one block of one view, then angles."""
    Pn = P / (np.median(P, axis=1, keepdims=True) + 1e-6)
    ang, conf, amb = batch_pointer(np.percentile(Pn, 85, axis=0)[None, :] - Pn)
    good = (conf >= min_conf) & (amb < 0.7)
    if good.sum() > 200:
        bg2 = np.empty(Pn.shape[1])
        for j, th in enumerate(W.ANG):
            far = good & (np.abs(W.wrap180(ang - th)) > 15)
            bg2[j] = np.median(Pn[far, j]) if far.sum() > 50 else np.percentile(Pn[:, j], 85)
        ang, conf, amb = batch_pointer(bg2[None, :] - Pn)
    return ang, conf, amb


# ======================================================================== slow dials

def dial_value(theta_cw, cuft_per_rev, rotation):
    """Gas value shown by a dial (0 .. cuft_per_rev), zero at 12 o'clock, digits increasing in the
    direction the pointer turns."""
    a = theta_cw if rotation.startswith("clockwise") else (360.0 - theta_cw) % 360.0
    return a / 360.0 * cuft_per_rev


def circ_median(values, period):
    """Robust centre of values on a circle of the given period (median of unwrapped deviations)."""
    v = np.asarray(values, float)
    if len(v) == 0:
        return np.nan
    ang = v / period * 2 * np.pi
    c = np.angle(np.mean(np.exp(1j * ang)))
    dev = (ang - c + np.pi) % (2 * np.pi) - np.pi
    return ((c + np.median(dev)) % (2 * np.pi)) / (2 * np.pi) * period


def register_reading(reg_top, reg_bottom, dials):
    """Last 4 digits of the meter (0 .. 10,000) from the 1,000 and 10,000 dials of one clip.
    Returns (value, ok)."""
    vals = {}
    for did in ("d3", "d4"):
        spec = dials[did]
        per_view = []
        for reg in (reg_top, reg_bottom):
            if reg is None:
                continue
            a, c, _ = W.pointer_from_dip(W.local_dip(reg[int(did[1]) - 1]))
            per_view.append((dial_value(a, spec["cu_ft_per_rev"], spec["rotation"]), c))
        vals[did] = per_view
    if not vals["d4"] or not vals["d3"]:
        return np.nan, False
    v4s = [v for v, _ in vals["d4"]]
    v3s = [v for v, _ in vals["d3"]]
    ok = True
    if len(v4s) == 2:   # the two views must agree on the 1,000 dial
        d = (v4s[0] - v4s[1] + 500) % 1000 - 500
        ok = abs(d) < 40
    v4 = circ_median(v4s, 1000) if ok else max(vals["d4"], key=lambda x: x[1])[0]   # disagree: more confident view
    v3 = circ_median(v3s, 10000)
    k = int(round((v3 - v4) / 1000.0)) % 10
    return (1000 * k + v4) % 10000, ok


# ======================================================================== main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--min-conf", type=float, default=6.0)
    ap.add_argument("--out-name", default="stage3", help="output folder inside the results folder (default stage3)")
    ap.add_argument("--settings", type=Path, default=None,
                    help="settings file for this recording (known readings etc.)")
    ap.add_argument("--anchor-time", help="time of a known reading (replaces the anchors in the settings file)")
    ap.add_argument("--anchor-reading", type=float)
    args = ap.parse_args()
    global MAX_RATE_CUFT_MIN
    cfg_all = SETTINGS.load(args.settings)
    MAX_RATE_CUFT_MIN = float(cfg_all["meters"]["shipping_dial"]["max_flow_cuft_per_min"])
    ANCHORS[:] = SETTINGS.readings(cfg_all, "shipping_dial", "anchor")
    CHECKS[:] = SETTINGS.readings(cfg_all, "shipping_dial", "check")
    if args.anchor_time and args.anchor_reading is not None:
        ANCHORS[:] = [(args.anchor_time, args.anchor_reading, "given on the command line")]
    print(f"Settings: {cfg_all['_file']} ({len(ANCHORS)} anchors, {len(CHECKS)} checks)")

    results = args.results.expanduser().resolve()
    out = results / args.out_name
    cache_root = results / "stage3" / "cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plots").mkdir(exist_ok=True)
    marks = json.loads((results / "stage2" / "marks.json").read_text())["sessions"]
    meters = json.loads((HERE / "meters.json").read_text())
    dials = {d["id"]: d for d in meters["shipping_dial"]["dials"]}

    # ---------------- sessions and their clips
    sessions = []
    for key, e in marks.items():
        if e.get("meter") != "shipping_dial" or not str(e.get("status", "")).startswith("ok"):
            continue
        if not set(e["views"]) & {"top", "bottom"}:
            continue
        if set(e["views"]) != {"top", "bottom"}:
            print(f"{key}: only the {'/'.join(e['views'])} view shows the meter; read from that view alone")
        clips = []
        with open(results / e["camera"] / "clips.csv") as fh:
            for r in csv.DictReader(fh):
                if e["start"] <= r["start_local"] <= e["end"] and r.get("width") and r.get("keyframes") not in ("0", ""):
                    if "camera_moved_in_clip" in (r.get("flags") or ""):
                        continue      # geometry changes partway through; the slow dials bridge it instead
                    clips.append(r)
        cfg = {"views": e["views"], "test_dial": "d6", "test_dial_cuft_per_rev": 5.0,
               "reference_image": str(results / "stage2" / e["ref_image"])}
        sessions.append({"key": key, "cfg": cfg, "clips": clips, "entry": e})
    if not sessions:
        sys.exit("No verified Shipping sessions in stage2/marks.json. Run stage2_auto.py first.")
    print(f"{len(sessions)} Shipping sessions, {sum(len(s['clips']) for s in sessions)} clips")

    # ---------------- per clip work
    read_problems = []
    jobs = []
    for si, s in enumerate(sessions):
        cdir = cache_root / s["key"].replace("/", "_s")
        cdir.mkdir(parents=True, exist_ok=True)
        s["cache_dir"] = cdir
        for r in s["clips"]:
            cf = cdir / (CS.stem(r["path"]) + f"_fps{args.fps:g}.npz")
            if not cf.exists():
                jobs.append((r["path"], s["cfg"], args.fps, str(cf)))
    if jobs:
        jobs.sort(key=lambda j: j[1]["reference_image"])          # fewer reference image reloads
        print(f"Processing {len(jobs)} clips with {args.workers} workers (cached clips are skipped) ...")
        t0 = time.time()
        with ProcessPoolExecutor(args.workers) as ex:
            futs = {ex.submit(job_fn, j): j[0] for j in jobs}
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

    # ---------------- load, pointer angles per session and 4 hour block
    t_ref = min(datetime.fromisoformat(s["clips"][0]["start_local"]) for s in sessions if s["clips"])
    t_ref = t_ref.replace(minute=0, second=0, microsecond=0)
    allT, allA, allC, allS = [], [], [], []
    regs, qcs, view_stats = [], [], []
    for si, s in enumerate(sessions):
        # group this session's clips into 4 hour blocks, and load one block at a time (memory)
        files = []
        for r in s["clips"]:
            cf = s["cache_dir"] / (CS.stem(r["path"]) + f"_fps{args.fps:g}.npz")
            if cf.exists():
                t0c = (datetime.fromisoformat(r["start_local"]) - t_ref).total_seconds()
                files.append((t0c, cf))
        if not files:
            continue
        files.sort()
        blocks = {}
        for t0c, cf in files:
            blocks.setdefault(int(t0c // BLOCK_S), []).append(cf)
        T_l, res_l = [], {"top": [], "bottom": []}
        for b, cfs in sorted(blocks.items()):
            Tb, PTb, PBb = [], [], []
            for cf in cfs:
                z = np.load(cf, allow_pickle=False)
                if "times" not in z:
                    meta0 = json.loads(str(z["meta"])) if "meta" in z else {}
                    read_problems.append((CS.short(meta0.get("path", cf.name)), "too few frames could be decoded "
                                          + (f"({meta0['error'][-120:]})" if meta0.get("error") else "")))
                    continue
                meta = json.loads(str(z["meta"]))
                if PT.drop_clip():
                    continue
                base = (datetime.fromisoformat(meta["t0"]) - t_ref).total_seconds()
                Tb.append(base + z["times"])
                nfr = len(z["times"])

                def prof_or_blank(key, view):          # a view that does not show the meter: flat, never used
                    p = z[key]
                    return PT.profiles(p, view) if len(p) == nfr else np.ones((nfr, len(W.ANG)), np.float32)
                PTb.append(prof_or_blank("prof_top", "top"))
                PBb.append(prof_or_blank("prof_bottom", "bottom"))
                regs.append({"t": base + 30.0,
                             "top": PT.profiles(z["reg_top"], "top") if np.size(z["reg_top"]) else None,
                             "bottom": PT.profiles(z["reg_bottom"], "bottom") if np.size(z["reg_bottom"]) else None,
                             "session": si})
                if np.size(z["qc_top"]):
                    qcs.append({"t": base, "every": float(z["qc_every"]), "top": z["qc_top"], "R": float(z["R_top"]),
                                "up": s["cfg"]["views"]["top"]["up"], "session": si})
            if not Tb:
                continue
            Tb = np.concatenate(Tb)
            T_l.append(Tb)
            for view, Pl in (("top", PTb), ("bottom", PBb)):
                res_l[view].append(angles_for_block(np.concatenate(Pl).astype(np.float32), args.min_conf))
            del PTb, PBb
        if not T_l:
            continue
        T = np.concatenate(T_l)
        res = {v: tuple(np.concatenate([r[k] for r in res_l[v]]) for k in range(3)) for v in ("top", "bottom")}
        order = np.argsort(T, kind="stable")
        T = T[order]
        res = {v: tuple(x[order] for x in res[v]) for v in res}
        at, ct, mt = res["top"]
        ab, cb, mb = res["bottom"]
        gt = (ct >= args.min_conf) & (mt < 0.7)
        gb = (cb >= args.min_conf) & (mb < 0.7)
        both = gt & gb
        offset = float(np.rad2deg(np.angle(np.mean(np.exp(1j * np.deg2rad(at[both] - ab[both])))))) if both.sum() > 20 else 0.0
        ab_c = (ab + offset) % 360
        agree = both & (np.abs(W.wrap180(at - ab_c)) < 20)
        fused = np.full(len(T), np.nan)
        fconf = np.zeros(len(T))
        z = np.clip(ct, 0, None) * np.exp(1j * np.deg2rad(at)) + np.clip(cb, 0, None) * np.exp(1j * np.deg2rad(ab_c))
        fused[agree] = np.rad2deg(np.angle(z[agree])) % 360
        fconf[agree] = (ct + cb)[agree]
        for m_, a_, c_ in ((gt & ~gb, at, ct), (gb & ~gt, ab_c, cb)):
            fused[m_], fconf[m_] = a_[m_], c_[m_]
        valid = ~np.isnan(fused)
        view_stats.append({"session": s["key"], "frames": int(len(T)), "usable": int(valid.sum()),
                           "both": int(agree.sum()), "disagree": int((both & ~agree).sum()), "offset": round(offset, 1)})
        allT.append(T[valid]); allA.append(fused[valid]); allC.append(fconf[valid]); allS.append(np.full(valid.sum(), si))
        print(f"  {s['key']}: {len(T)} frames, {100 * valid.mean():.1f}% usable, view offset {offset:+.1f} deg", flush=True)

    if not allT:
        sys.exit("No frames could be read from any clip (see 'clip failed' messages above).")
    T = np.concatenate(allT); A = np.concatenate(allA); C = np.concatenate(allC); S = np.concatenate(allS)
    order = np.argsort(T, kind="stable")
    T, A, C, S = T[order], A[order], C[order], S[order]

    # ---------------- direction, segments, unwrap
    steps = W.wrap180(np.diff(A))
    moving = (np.abs(steps) > 1.5) & (np.abs(steps) < 45) & (np.diff(T) < 1.6)
    direction = 1.0 if moving.sum() < 20 or np.median(steps[moving]) > 0 else -1.0
    AF = (A * direction) % 360
    breaks = np.where(np.diff(T) > SEGMENT_BREAK_S)[0]
    seg_bounds = list(zip(np.r_[0, breaks + 1], np.r_[breaks + 1, len(T)]))
    segs = []
    for a0, a1 in seg_bounds:
        tv, af, cv, sv, raw = T[a0:a1], AF[a0:a1], C[a0:a1], S[a0:a1], A[a0:a1]
        cum, acc, gaps = W.unwrap_forward(tv, af, cv, bridge_after_s=12.0)
        segs.append({"t": tv[acc], "cum": cum[acc], "conf": cv[acc], "sess": sv[acc], "raw": raw[acc], "bridges": gaps})

    # per turn correction, calibrated per session on steady firings
    hcoefs = {}
    chunks_by_s = {}
    for sg in segs:
        if len(sg["t"]) < 50:
            continue
        g = np.arange(np.floor(sg["t"][0]), np.ceil(sg["t"][-1]) + 1)
        V0, f0 = W.grid_volume(g, sg["t"], W.pava(sg["cum"], np.clip(sg["conf"], 1, None)) / 72.0)
        for fs, fe in W.find_firings(V0, f0):
            for si in np.unique(sg["sess"]):
                chunks_by_s.setdefault(int(si), []).append((g[fs], g[fe], sg))
    for si, items in chunks_by_s.items():
        tv_l, cum_l, ang_l, fir = [], [], [], []
        for fs, fe, sg in items:
            m = (sg["t"] >= fs) & (sg["t"] <= fe) & (sg["sess"] == si)
            tv_l.append(sg["t"][m]); cum_l.append(sg["cum"][m]); ang_l.append(sg["raw"][m]); fir.append((fs, fe))
        h, n = W.per_turn_correction(np.concatenate(tv_l), np.concatenate(cum_l), np.concatenate(ang_l), fir)
        hcoefs[si] = (h, n)
    for sg in segs:
        for si in np.unique(sg["sess"]):
            if int(si) in hcoefs:
                m = sg["sess"] == si
                sg["cum"][m] = sg["cum"][m] - W.harmonic(hcoefs[int(si)][0], sg["raw"][m])
        sg["vol"] = W.pava(sg["cum"], np.clip(sg["conf"], 1, None)) / 360.0 * 5.0 if len(sg["t"]) else np.zeros(0)
        if len(sg["vol"]):
            sg["vol"] = sg["vol"] - sg["vol"][0]

    # ---------------- slow dial readings per clip, attached to segments
    reg_t = np.array([r["t"] for r in regs])
    reg_v, reg_ok = [], []
    for r in regs:
        v, ok = register_reading(r["top"], r["bottom"], dials)
        reg_v.append(v); reg_ok.append(ok)
    reg_v, reg_ok = np.array(reg_v), np.array(reg_ok)

    def seg_register_at(sg, where, n=6):
        """Last 4 digits of the reading at the start or end of a segment, from up to n nearby clips,
        each moved to the segment edge with the test dial volume."""
        if len(sg["t"]) < 2:
            return np.nan, 0
        within = (reg_t >= sg["t"][0]) & (reg_t <= sg["t"][-1]) & ~np.isnan(reg_v)
        inside = np.where(within & reg_ok)[0]          # clips where both views agree on the 1,000 dial
        if len(inside) < 3:
            inside = np.where(within)[0]               # otherwise use the more confident view
        if len(inside) == 0:
            return np.nan, 0
        pick = inside[-n:] if where == "end" else inside[:n]
        vol_at = np.interp(reg_t[pick], sg["t"], sg["vol"])
        edge = sg["vol"][-1] if where == "end" else 0.0
        return circ_median((reg_v[pick] + (edge - vol_at)) % 10000, 10000), len(pick)

    # self check of the slow dials inside long segments: do they agree with the test dial?
    reg_check = []
    for sg in segs:
        if len(sg["t"]) and sg["t"][-1] - sg["t"][0] > 2 * 3600:
            a, na = seg_register_at(sg, "start")
            b, nb = seg_register_at(sg, "end")
            if na and nb:
                d_reg = (b - a) % 10000
                d_test = sg["vol"][-1]
                err = (d_reg - d_test + 5000) % 10000 - 5000
                reg_check.append(err)

    # ---------------- join segments across gaps
    n = len(segs)
    edge_start = [seg_register_at(sg, "start") if len(sg["t"]) else (np.nan, 0) for sg in segs]
    edge_end = [seg_register_at(sg, "end") if len(sg["t"]) else (np.nan, 0) for sg in segs]
    seg_vol = [float(sg["vol"][-1]) if len(sg["vol"]) else 0.0 for sg in segs]

    def edge_rate(sg, where, span=60.0):
        """Flow (cu ft/min) over the first or last minute of a segment."""
        if len(sg["t"]) < 2:
            return np.nan
        m = sg["t"] >= sg["t"][-1] - span if where == "end" else sg["t"] <= sg["t"][0] + span
        tt, vv = sg["t"][m], sg["vol"][m]
        return (vv[-1] - vv[0]) / max(tt[-1] - tt[0], 1.0) * 60.0 if len(tt) > 1 else np.nan

    def rate_around(p, q):
        """Flow (cu ft/min) over the hour before segment p ends and the hour after segment q starts."""
        r = [x for x in (edge_rate(segs[p], "end", 3600.0), edge_rate(segs[q], "start", 3600.0)) if np.isfinite(x)]
        return float(np.mean(r)) if r else np.nan

    joins, how_of, gap_s_of, cap_of = [0.0] * n, [""] * n, [0.0] * n, [0.0] * n
    pending = set()
    for i in range(1, n):
        A_, B_ = segs[i - 1], segs[i]
        if not len(A_["t"]) or not len(B_["t"]):
            how_of[i] = "empty segment"
            continue
        gap_s = float(B_["t"][0] - A_["t"][-1])
        gap_s_of[i] = gap_s
        cap_of[i] = MAX_RATE_CUFT_MIN * gap_s / 60.0 + 2.0          # most the burner can use in the gap
        w = float(W.wrap180((B_["raw"][0] - A_["raw"][-1]) * direction))   # test dial movement mod 1 turn
        idle = edge_rate(A_, "end") < 0.5 and edge_rate(B_, "start") < 0.5
        ra, na = edge_end[i - 1]
        rb, nb = edge_start[i]
        if not (na and nb):
            pending.add(i)                                         # solved below, over a wider span
            continue
        d = (rb - ra) % 10000
        if d > 10000 - 40:                                         # a few cu ft "backwards" is noise
            d = 0.0
        how = f"slow dials ({na}+{nb} clips)"
        if idle and d < 15 and -20.0 <= w <= 180.0:
            d, how = max(w, 0.0) / 72.0, "test dial (burner off on both sides)"
        if d > cap_of[i]:
            # more than the burner can use: the slow dials were misread (fog, glare); use the flow around the gap
            fr = rate_around(i - 1, i)
            if np.isfinite(fr):
                how = (f"slow dials said {d:.0f} cu ft, more than the burner can use; filled at the flow rate around "
                       f"the gap ({fr:.1f} cu ft/min) (CHECK); capped")
                d = min(fr * gap_s / 60.0, cap_of[i])
            else:
                how += f"; capped at the burner maximum ({cap_of[i]:.0f} cu ft; slow dials said {d:.0f}) (CHECK)"
                d = cap_of[i]
        joins[i], how_of[i] = d, how

    # gaps with no slow dial reading at their ends (fog, glare): solve them together, from the nearest
    # reliable slow dial readings before and after, minus everything the test dial measured in between
    for i in sorted(pending):
        if i not in pending:
            continue
        p = i - 1
        while p >= 0 and not edge_end[p][1]:
            p -= 1
        q = i
        while q < n and not edge_start[q][1]:
            q += 1
        if p < 0 or q >= n:
            for k in [k for k in pending if (p < k <= q)]:
                how_of[k] = "no slow dial reading anywhere nearby; assumed 0 (CHECK)"
                pending.discard(k)
            continue
        K = [k for k in range(p + 1, q + 1) if k in pending]
        known = sum(seg_vol[sidx] for sidx in range(p + 1, q)) + sum(joins[k] for k in range(p + 1, q + 1) if k not in K)
        total = (edge_start[q][0] - edge_end[p][0]) % 10000
        if total > 10000 - 40:
            total = 0.0
        remaining = total - known
        cap = sum(cap_of[k] for k in K)
        note = ""
        if remaining < 0:
            note, remaining = f"; slow dials {remaining:+.0f} cu ft below the test dial, set to 0", 0.0
        span_s = sum(gap_s_of[k] for k in K) or 1.0
        if remaining > cap:
            fr = rate_around(p, q)
            if np.isfinite(fr):
                note = (f"; slow dials said {remaining:.0f} cu ft, more than the burner can use: filled at the flow "
                        f"rate around the gaps ({fr:.1f} cu ft/min) (CHECK); capped")
                remaining = min(fr * span_s / 60.0, cap)
            else:
                note, remaining = f"; capped at the burner maximum ({cap:.0f} cu ft) (CHECK)", cap
        t_from = (t_ref + timedelta(seconds=float(segs[p]['t'][-1]))).strftime("%d %b %H:%M")
        t_to = (t_ref + timedelta(seconds=float(segs[q]['t'][0]))).strftime("%d %b %H:%M")
        for k in K:
            joins[k] = remaining * gap_s_of[k] / span_s
            how_of[k] = f"slow dials {t_from} to {t_to}, shared over {len(K)} gaps{note}"
            pending.discard(k)

    # ---------------- extra anchors: make the chain agree with every trusted reading
    def seg_at(tsec):
        for i, sg in enumerate(segs):
            if len(sg["t"]) and sg["t"][0] <= tsec <= sg["t"][-1]:
                return i
        return None

    def chain_pos(i, tsec):
        return sum(seg_vol[k - 1] + joins[k] for k in range(1, i + 1)) + float(np.interp(tsec, segs[i]["t"], segs[i]["vol"]))

    anchors_used, anchor_notes = [], []
    for ts, val, src in ANCHORS:
        tsec = (datetime.fromisoformat(ts) - t_ref).total_seconds()
        i = seg_at(tsec)
        if i is not None:
            anchors_used.append((tsec, i, val, ts, src))
        else:
            anchor_notes.append(f"  anchor {ts[:19].replace('T', ' ')} not in any segment, not used")
    anchors_used.sort()
    for (t1, i1, v1, ts1, _), (t2, i2, v2, ts2, _) in zip(anchors_used, anchors_used[1:]):
        D = (v2 - v1) - (chain_pos(i2, t2) - chain_pos(i1, t1))
        span = [k for k in range(i1 + 1, i2 + 1) if gap_s_of[k] > 0]
        tiers = [[k for k in span if "capped" in how_of[k] or "assumed" in how_of[k]],
                 [k for k in span if "shared" in how_of[k]], span]
        left, moved = D, {}
        for tier in tiers:
            for _ in range(20):
                room = [k for k in tier if (left > 0 and joins[k] < cap_of[k] - 1e-6) or (left < 0 and joins[k] > 1e-6)]
                if abs(left) < 0.05 or not room:
                    break
                tot = sum(gap_s_of[k] for k in room)
                for k in room:
                    new_j = float(np.clip(joins[k] + left * gap_s_of[k] / tot, 0.0, cap_of[k]))
                    moved[k] = moved.get(k, 0.0) + new_j - joins[k]
                    joins[k] = new_j
                left = D - sum(moved.values())
        for k, mv in moved.items():
            if abs(mv) >= 0.05:
                how_of[k] += f"; adjusted {mv:+.1f} cu ft to fit the readings at {ts1[5:16].replace('T', ' ')} and {ts2[5:16].replace('T', ' ')}"
        anchor_notes.append(f"  {ts1[:16].replace('T', ' ')} to {ts2[:16].replace('T', ' ')}: chain was {D:+.1f} cu ft off, "
                            f"spread over {len([k for k in moved if abs(moved[k]) >= 0.05])} gaps"
                            + (f"; {left:+.1f} cu ft could not be placed (CHECK)" if abs(left) >= 0.5 else ""))

    offsets, gap_rows = [0.0], []
    for i in range(1, n):
        offsets.append(offsets[-1] + seg_vol[i - 1] + joins[i])
        if len(segs[i - 1]["t"]) and len(segs[i]["t"]):
            gap_rows.append({"from": segs[i - 1]["t"][-1], "to": segs[i]["t"][0], "seconds": gap_s_of[i],
                             "gas": joins[i], "how": how_of[i]})

    # ---------------- absolute reading anchored to the pilot reading
    if anchors_used:
        ta, seg_of, a_val = anchors_used[0][0], anchors_used[0][1], anchors_used[0][2]
        base = a_val - (offsets[seg_of] + np.interp(ta, segs[seg_of]["t"], segs[seg_of]["vol"]))
        absolute = True
    else:                                    # no known reading inside the footage: gas used since the start
        base, absolute = -offsets[0], False
        anchor_notes.append("  no anchor inside this footage: readings are gas used since the start, not the meter's own reading")

    # ---------------- 1 second grid for the whole period
    t_first = int(np.ceil(min(sg["t"][0] for sg in segs if len(sg["t"]))))
    t_last = int(np.floor(max(sg["t"][-1] for sg in segs if len(sg["t"]))))
    grid = np.arange(t_first, t_last + 1, dtype=float)
    reading = np.full(len(grid), np.nan)
    quality = np.full(len(grid), "gap", dtype=object)
    seg_id = np.full(len(grid), -1)
    for i, sg in enumerate(segs):
        if len(sg["t"]) == 0:
            continue
        m = (grid >= sg["t"][0]) & (grid <= sg["t"][-1])
        reading[m] = base + offsets[i] + np.interp(grid[m], sg["t"], sg["vol"])
        seg_id[m] = i
        near = np.full(m.sum(), np.inf)
        j = np.searchsorted(sg["t"], grid[m])
        for jj in (j - 1, j):
            ok = (jj >= 0) & (jj < len(sg["t"]))
            near[ok] = np.minimum(near[ok], np.abs(sg["t"][jj[ok]] - grid[m][ok]))
        q = np.where(near <= 1.0, "measured", "interpolated").astype(object)
        for g in sg["bridges"]:
            q[(grid[m] > g["from"]) & (grid[m] < g["to"])] = "bridged"
        quality[m] = q
    gapm = np.isnan(reading)
    idx = np.where(~gapm)[0]
    reading[gapm] = np.interp(grid[gapm], grid[idx], reading[idx])     # straight line across gaps, flagged
    V = reading - reading[0]
    flow = np.full(len(grid), np.nan)
    h = 5
    same = (seg_id[2 * h:] == seg_id[:-2 * h]) & (seg_id[2 * h:] >= 0)
    flow[h:-h] = np.where(same, (V[2 * h:] - V[:-2 * h]) / (2 * h) * 60.0, np.nan)
    per_s = np.concatenate([[0.0], np.diff(V)])
    firings = W.find_firings(V, flow)
    times = [t_ref + timedelta(seconds=float(s)) for s in grid]

    # ---------------- outputs
    with open(out / "shipping_readings_1s.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["time_local", "time_utc", "meter_reading_cuft", "gas_used_this_second_cuft",
                     "flow_cuft_per_min", "quality", "segment"])
        for i in range(len(grid)):
            tt = times[i]
            wr.writerow([tt.isoformat(timespec="seconds"), tt.astimezone(timezone.utc).isoformat(timespec="seconds"),
                         f"{reading[i]:.2f}", f"{per_s[i]:.4f}" if quality[i] != "gap" else "",
                         "" if np.isnan(flow[i]) else f"{flow[i]:.2f}", quality[i], seg_id[i]])
    with open(out / "shipping_firings.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["firing", "start_local", "end_local", "duration_s", "gas_used_cuft", "mean_rate_cuft_per_min"])
        for n_, (s0, e0) in enumerate(firings, 1):
            used = V[e0] - V[s0]
            wr.writerow([n_, times[s0].isoformat(timespec="seconds"), times[e0].isoformat(timespec="seconds"),
                         e0 - s0, f"{used:.2f}", f"{used / max(e0 - s0, 1) * 60:.2f}"])
    with open(out / "shipping_gaps.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["gap_start_local", "gap_end_local", "minutes", "gas_used_across_gap_cuft", "method"])
        for g in gap_rows:
            wr.writerow([(t_ref + timedelta(seconds=g["from"])).isoformat(timespec="seconds"),
                         (t_ref + timedelta(seconds=g["to"])).isoformat(timespec="seconds"),
                         f"{g['seconds'] / 60:.1f}", f"{g['gas']:.1f}", g["how"]])

    # daily and hourly tables
    day_key = np.array([t.strftime("%Y-%m-%d") for t in times])
    hour_key = np.array([t.strftime("%Y-%m-%d %H:00") for t in times])
    fstart = np.array([times[s0].strftime("%Y-%m-%d") for s0, _ in firings])
    with open(out / "shipping_daily_summary.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["date", "hours_covered", "measured_percent", "gap_minutes", "gas_used_cuft",
                     "firings", "burner_on_hours", "mean_firing_rate_cuft_per_min", "reading_start", "reading_end"])
        for d in sorted(set(day_key)):
            m = np.where(day_key == d)[0]
            on = sum(e0 - s0 for s0, e0 in firings if day_key[s0] == d)
            fr = [(V[e0] - V[s0]) / max(e0 - s0, 1) * 60 for s0, e0 in firings if day_key[s0] == d]
            wr.writerow([d, f"{len(m) / 3600:.2f}", f"{100 * np.mean(quality[m] == 'measured'):.1f}",
                         f"{np.sum(quality[m] == 'gap') / 60:.0f}", f"{reading[m[-1]] - reading[m[0]]:.1f}",
                         int(np.sum(fstart == d)), f"{on / 3600:.2f}", f"{np.mean(fr):.2f}" if fr else "",
                         f"{reading[m[0]]:.1f}", f"{reading[m[-1]]:.1f}"])
    with open(out / "shipping_hourly.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["hour_local", "gas_used_cuft", "measured_percent"])
        for hk in sorted(set(hour_key)):
            m = np.where(hour_key == hk)[0]
            wr.writerow([hk, f"{reading[m[-1]] - reading[m[0]]:.2f}", f"{100 * np.mean(quality[m] == 'measured'):.0f}"])

    # checks against the pilot readings
    chk_lines = []
    for ts, val, src in (CHECKS if absolute else []):
        tc = (datetime.fromisoformat(ts) - t_ref).total_seconds()
        if t_first <= tc <= t_last:
            got = float(np.interp(tc, grid, reading))
            q = quality[int(np.clip(round(tc - t_first), 0, len(grid) - 1))]
            used = any(abs((datetime.fromisoformat(ts) - datetime.fromisoformat(a[3])).total_seconds()) < 1 for a in anchors_used)
            chk_lines.append(f"  {ts[:19].replace('T', ' ')}: {got:,.1f} vs {val:,.1f} ({src}), "
                             f"difference {got - val:+.1f} cu ft [{q}]" + (" (used as an anchor, not a check)" if used else ""))
        else:
            chk_lines.append(f"  {ts[:19].replace('T', ' ')}: outside the processed period")
    if not absolute:
        chk_lines.append("  not possible without an anchor inside this footage")
    qn = {q: int(np.sum(quality == q)) for q in ("measured", "interpolated", "bridged", "gap")}
    lines = [
        f"Shipping meter, {times[0]:%Y-%m-%d %H:%M:%S} to {times[-1]:%Y-%m-%d %H:%M:%S} {times[0]:%Z}",
        f"Sessions read: {len(sessions)}; segments: {len(segs)}; gaps joined by the slow dials: {len(gap_rows)}",
        f"Test dial turns {'clockwise' if direction > 0 else 'counterclockwise'} (as seen by the camera)",
        f"Gas used over the period: {reading[-1] - reading[0]:,.1f} cu ft",
        f"Meter reading: {reading[0]:,.1f} at start, {reading[-1]:,.1f} at end "
        + ("(fitted to the anchors below)" if absolute else "(relative: no anchor inside this footage)"),
        f"1 s rows: {len(grid)}; " + ", ".join(f"{k} {v} ({100 * v / len(grid):.1f}%)" for k, v in qn.items()),
        f"Burner firings: {len(firings)}",
        "Anchors (trusted readings the whole chain is fitted to):",
        *[f"  {a[3][:19].replace('T', ' ')}: {a[2]:,.1f} ({a[4]})" for a in anchors_used], *anchor_notes,
        "Checks against known readings:", *chk_lines,
        "Slow dial accuracy (gas used across long segments, slow dials minus test dial): " +
        (f"median {np.median(reg_check):+.1f}, worst {max(reg_check, key=abs):+.1f} cu ft over {len(reg_check)} segments"
         if reg_check else "no segment longer than 2 h"),
        "Per session:",
        *[f"  {v['session']}: {v['frames']} frames, {100 * v['usable'] / max(v['frames'], 1):.1f}% usable "
          f"(both views {v['both']}, disagree {v['disagree']}), view offset {v['offset']:+.1f} deg, per turn correction "
          + (f"{np.hypot(*hcoefs[i][0][:2]):.1f}/{np.hypot(*hcoefs[i][0][2:]):.1f} deg" if i in hcoefs else "none")
          for i, v in enumerate(view_stats)],
        "Gaps (gas used measured with the slow dials):",
        *[f"  {(t_ref + timedelta(seconds=g['from'])):%m-%d %H:%M:%S} to {(t_ref + timedelta(seconds=g['to'])):%m-%d %H:%M:%S}"
          f" ({g['seconds'] / 60:.1f} min): {g['gas']:.1f} cu ft, {g['how']}" for g in gap_rows],
    ]
    lines.append(f"Clips that could not be read in this stage: {len(read_problems)}"
                 + (" (listed in read_problems.csv)" if read_problems else ""))
    with open(out / "read_problems.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["file", "problem"])
        wr.writerows(read_problems)
    (out / "shipping_summary.txt").write_text("\n".join(lines) + "\n")

    # ---------------- README for the people receiving the data
    n_gap_cap = sum("CHECK" in g["how"] for g in gap_rows)
    readme = f"""SHIPPING BUILDING GAS METER: 1 SECOND READINGS FROM VIDEO
{times[0]:%d %B %Y %H:%M} to {times[-1]:%d %B %Y %H:%M} (New York time, EDT)

FILES
  shipping_readings_1s.csv     one row per second ({len(grid):,} rows)
  shipping_daily_summary.csv   one row per day
  shipping_hourly.csv          gas used per hour
  shipping_firings.csv         every burner firing ({len(firings)})
  shipping_gaps.csv            every stretch without usable video, and the gas used across it
  plots/                       whole period overview and one plot per day

COLUMNS IN shipping_readings_1s.csv
  time_local                  New York local time (EDT, UTC-4)
  time_utc                    the same moment in UTC
  meter_reading_cuft          the meter's register reading, temperature compensated cubic feet (index is
                              labelled "TEMP. COMP. CU. FT. @ 60F")
  gas_used_this_second_cuft   change in the reading since the previous second (noisy one second at a time;
                              use flow for rates)
  flow_cuft_per_min           flow rate over a 10 second window (blank where it would span a gap)
  quality                     measured     = read directly from video within 1 s
                              interpolated = between readings 1 to 12 s apart
                              bridged      = short blocked stretch, filled from the flow on either side
                              gap          = no usable video; the reading is a straight line between the
                                             two ends, and the total across the gap comes from the slow
                                             dials (see shipping_gaps.csv)
  segment                     number of the continuous stretch of video the row belongs to

HOW IT WAS MEASURED
  The "FIVE FEET" test dial (5 cu ft per turn) is read automatically twice a second in both camera views.
  Its angle is converted to gas volume and kept moving forward only. Across gaps in the video the slower
  1,000 and 10,000 cu ft per turn dials measure the gas used. The absolute reading is fitted to these
  trusted readings (where gaps sit between two of them, the gaps are adjusted so the totals agree):
""" + "\n".join(f"    {a[2]:,.1f} cu ft at {a[3][:19].replace('T', ' ')} ({a[4]})" for a in anchors_used) + f"""

ACCURACY
  Within video: about +/-0.1 cu ft at any second, better over a whole firing.
  Across each gap: about +/-10 to 20 cu ft where the slow dials are clearly visible at both ends. Where they
  were not (fog, glare) the gap is estimated less well, by up to several hundred cu ft over an hour; those gaps
  are marked CHECK ({n_gap_cap} here). A known reading on each side of such a gap removes that error.
  Coverage: {100 * qn['measured'] / len(grid):.1f}% of seconds measured directly, {100 * qn['gap'] / len(grid):.1f}% in gaps.

CHECKS AGAINST INDEPENDENT READINGS
""" + "\n".join(chk_lines) + "\n"
    (out / "README_shipping_data.txt").write_text(readme)
    print("\n".join(lines))

    # ---------------- plots
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
        step = max(1, len(grid) // 20000)
        tx = times[::step]
        fig, ax = plt.subplots(2, 1, figsize=(14, 7), sharex=True)
        ax[0].plot(tx, reading[::step], lw=1, color="#1f4e79")
        gm = quality[::step] == "gap"
        ax[0].plot(np.array(tx)[gm], reading[::step][gm], ".", ms=1, color="#c0504d", label="across gaps (slow dials)")
        ax[0].set_ylabel("meter reading (cu ft)")
        ax[0].ticklabel_format(axis="y", useOffset=False, style="plain")
        ax[0].legend(loc="upper left", markerscale=6)
        hk_sorted = sorted(set(hour_key))
        hv = [reading[np.where(hour_key == hk)[0][-1]] - reading[np.where(hour_key == hk)[0][0]] for hk in hk_sorted]
        ax[1].bar([datetime.fromisoformat(hk).replace(tzinfo=TZ) for hk in hk_sorted], hv, width=1 / 24, color="#ed7d31")
        ax[1].set_ylabel("gas per hour (cu ft)")
        ax[1].xaxis.set_major_formatter(mdates.DateFormatter("%d %b", tz=TZ))
        fig.suptitle(f"Shipping meter: {reading[-1] - reading[0]:,.0f} cu ft over the period")
        fig.tight_layout()
        fig.savefig(out / "plots" / "overview_week.png", dpi=120)
        plt.close(fig)
        for d in sorted(set(day_key)):
            m = np.where(day_key == d)[0]
            fig, ax = plt.subplots(2, 1, figsize=(13, 6), sharex=True)
            tt = [times[i] for i in m]
            ax[0].plot(tt, reading[m], lw=1, color="#1f4e79")
            ax[0].ticklabel_format(axis="y", useOffset=False, style="plain")
            ax[0].set_ylabel("meter reading (cu ft)")
            ax[1].plot(tt, flow[m], lw=0.6, color="#c0504d")
            ax[1].set_ylabel("flow (cu ft/min)")
            gmask = quality[m] == "gap"
            if gmask.any():
                ax[1].fill_between(tt, 0, 12, where=gmask, color="#bbbbbb", alpha=0.4, lw=0, label="no footage")
                ax[1].legend(loc="upper right")
            ax[1].xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=TZ))
            fig.suptitle(f"Shipping meter {d}: {reading[m[-1]] - reading[m[0]]:.0f} cu ft")
            fig.tight_layout()
            fig.savefig(out / "plots" / f"day_{d}.png", dpi=110)
            plt.close(fig)
    except Exception as exc:
        print(f"(plots skipped: {exc})")

    # ---------------- QC sheet: test dial crops across the week with the detected pointer
    try:
        import cv2
        tiles = []
        pick = qcs[:: max(1, len(qcs) // 70)][:70]
        for q in pick:
            stack = q["top"]
            if np.ndim(stack) != 3 or len(stack) == 0:
                continue
            crop = stack[0]
            k = int(np.argmin(np.abs(T - q["t"])))
            if abs(T[k] - q["t"]) > 2:
                continue
            ang = A[k]
            im = cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR)
            c = np.array([crop.shape[1] / 2, crop.shape[0] / 2])
            up = np.array(q["up"]); rt = np.array([-up[1], up[0]])
            th = np.deg2rad(ang)
            tip = c + q["R"] * 0.9 * (np.cos(th) * up + np.sin(th) * rt)
            cv2.line(im, tuple(c.astype(int)), tuple(tip.astype(int)), (0, 200, 0), 1)
            im = cv2.resize(im, (128, 128), interpolation=cv2.INTER_CUBIC)
            cv2.putText(im, (t_ref + timedelta(seconds=q["t"])).strftime("%d %H:%M"), (2, 10),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.33, (255, 0, 0), 1)
            tiles.append(im)
        if tiles:
            while len(tiles) % 10:
                tiles.append(np.zeros_like(tiles[0]))
            cv2.imwrite(str(out / "qc_pointer.jpg"),
                        np.vstack([np.hstack(tiles[i:i + 10]) for i in range(0, len(tiles), 10)]))
    except Exception as exc:
        print(f"(QC sheet skipped: {exc})")
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()

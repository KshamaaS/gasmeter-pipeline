"""
Stage 2 (automatic): find the meter in every camera session. No clicking.

    python3 stage2_auto.py ~/lamont/results

Reads the Stage 1 outputs (results/<camera>/sessions.csv and clips.csv). For every camera session:
  1. picks a clean daytime clip from the middle of the session and saves one full resolution frame
  2. finds the meter in it, separately in the top and bottom camera views, by matching against the
     built in references in meter_models.json (the Shipping dial meter and the NCL counter meter);
     it tries feature matching first, then outline (edge) template matching over size and rotation
  3. checks its own answer for the dial meter: at each of the 6 predicted dial positions it looks for
     the dark hub disc; the session is accepted only if at least 5 hubs are found AND they form the
     same pattern as the reference. Accepted hub positions replace the predicted ones.
  4. if that check fails it tries again starting from the previous accepted session, then tries the
     counter meter reference; if nothing passes, the session is flagged, never guessed.

Outputs in results/stage2/:
  marks.json            per session: meter type, status, dial (or counter window) positions per view,
                        and the numbers behind each check. This is the input for Stage 3.
  refs/<camera>_s<N>.jpg          the frame used for each session
  refs/<camera>_s<N>_marked.jpg   the same frame with what was found drawn on it
  review.jpg            all sessions side by side, for a quick look
  summary.txt           one line per session

Status values:
  ok           dial meter found and verified in both views
  ok_one_view  verified in one view only (the other is blocked, blurred or in glare)
  counter      NCL counter meter located and verified (its window shows digit wheels like the reference)
  flagged      nothing could be verified; Stage 3 skips these clips and lists them
  no_frame     no readable clip in the session

Requires: ffmpeg; pip install opencv-python numpy
"""
import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from stage2_mark import (load_sessions, pick_reference_clip, extract_frame, split, marked_image,  # noqa: E402
                         _sift_transform, _template_transform)
from window_readings import find_hub  # noqa: E402

MIN_HUBS = 5            # of 6 dial hubs that must be found
MAX_RMS = 0.15          # allowed misfit of the hub pattern, as a fraction of the dial radius
MIN_TEMPLATE = 0.25     # minimum outline match score for the counter meter
MIN_COUNTER_LIKENESS = 0.15   # the located window must show digit wheels like the reference (real: 0.3 to 0.8)


# ------------------------------------------------------------------ geometry

def view_points(geom):
    if "dials" in geom:
        return np.array([d["center"] for d in geom["dials"]], np.float32)
    return np.array([p for w in geom["windows"] for p in w["corners"]], np.float32)


def apply_transform(geom, M):
    """Move a view geometry (dials or counter windows) with a 2x3 similarity/affine transform."""
    g = json.loads(json.dumps(geom))
    A = M[:, :2]
    if "dials" in g:
        for d in g["dials"]:
            d["center"] = (A @ np.array(d["center"]) + M[:, 2]).round(1).tolist()
        g["radius"] = round(float(g["radius"] * np.sqrt(abs(np.linalg.det(A)))), 1)
        u = A @ np.array(g["up"])
        g["up"] = (u / (np.linalg.norm(u) + 1e-9)).round(4).tolist()
    else:
        for w in g["windows"]:
            w["corners"] = [(A @ np.array(p) + M[:, 2]).round(1).tolist() for p in w["corners"]]
    return g


def locate(src_img, src_geom, dst_img):
    """Transform taking src_geom (in src_img) to dst_img. Returns (M, how) or (None, how)."""
    pts = view_points(src_geom)
    g1 = cv2.cvtColor(src_img, cv2.COLOR_BGR2GRAY)
    g2 = cv2.cvtColor(dst_img, cv2.COLOR_BGR2GRAY)
    pad = 1.8 * src_geom.get("radius", 40)
    x0, y0 = np.maximum(pts.min(0) - 250, 0).astype(int)
    x1, y1 = (pts.max(0) + 250).astype(int)
    mask = np.zeros(g1.shape, np.uint8)
    mask[y0:y1, x0:x1] = 255
    M, n_in = _sift_transform(g1, mask, g2)
    if M is not None:
        return M, f"features ({n_in} matches)", 1.0
    box = (*np.maximum(pts.min(0) - pad, 0).astype(int), *(pts.max(0) + pad).astype(int))
    M, score = _template_transform(g1, box, g2)
    return M, f"outline match {score:.2f}", score


def verify_dials(img, geom):
    """Look for the dark hub disc near each predicted dial centre. Returns (geometry, checks)."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    R = geom["radius"]
    pred = np.array([d["center"] for d in geom["dials"]], float)
    found, ok = [], []
    for c in pred:
        inside = R <= c[0] < g.shape[1] - R and R <= c[1] < g.shape[0] - R
        h, good = find_hub(g, c, R) if inside else (c, False)
        if good and np.linalg.norm(h - c) > 0.35 * R:
            good = False
        found.append(h)
        ok.append(bool(good))
    found, ok = np.array(found), np.array(ok)
    checks = {"hubs_found": int(ok.sum()), "pattern_rms_px": None, "pattern_rms_frac": None}
    if ok.sum() < 3:
        return None, checks
    # do the found hubs form the reference pattern? fit a similarity from predicted to found
    M, _ = cv2.estimateAffinePartial2D(pred[ok].astype(np.float32), found[ok].astype(np.float32))
    if M is None:
        return None, checks
    fit = cv2.transform(pred.reshape(-1, 1, 2).astype(np.float32), M).reshape(-1, 2)
    rms = float(np.sqrt(np.mean(np.sum((fit[ok] - found[ok]) ** 2, axis=1))))
    checks.update(pattern_rms_px=round(rms, 2), pattern_rms_frac=round(rms / R, 3))
    if ok.sum() < MIN_HUBS or rms > MAX_RMS * R:
        return None, checks
    out = json.loads(json.dumps(geom))
    for i, d in enumerate(out["dials"]):
        d["center"] = (found[i] if ok[i] else fit[i]).round(1).tolist()
    return out, checks


def counter_likeness(view_img, win, ref_strip):
    """How much the window looks like the reference counter: correlation of the vertical edges (digit strokes)
    in the straightened windows. Real NCL windows score 0.3 to 0.8; other objects score near 0 or below."""
    import stage4_counter as S4
    g = cv2.cvtColor(view_img, cv2.COLOR_BGR2GRAY)
    s = S4.strip_from(g, win["corners"], win["wheels"])

    def edges(x):
        x = np.abs(cv2.Sobel(x.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3))
        x -= x.mean()
        return x / (np.linalg.norm(x) + 1e-6)
    return float((edges(s) * edges(ref_strip)).sum())


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path, help="Stage 1 results folder (one folder per camera inside)")
    ap.add_argument("--models", type=Path, default=HERE / "meter_models.json")
    args = ap.parse_args()

    results = args.results.expanduser()
    out_dir = results / "stage2"
    (out_dir / "refs").mkdir(parents=True, exist_ok=True)
    models = json.loads(args.models.read_text())
    ref_imgs = {k: cv2.imread(str(HERE / m["reference_image"])) for k, m in models.items() if not k.startswith("_")}
    for k, im in ref_imgs.items():
        if im is None:
            sys.exit(f"Reference image for {k} not found: {HERE / models[k]['reference_image']}")

    import stage4_counter as S4
    ref_strips = {}
    for view, vimg in split(ref_imgs["ncl_counter"]).items():
        g = cv2.cvtColor(vimg, cv2.COLOR_BGR2GRAY)
        ref_strips[view] = {w["name"]: S4.strip_from(g, w["corners"], w["wheels"])
                            for w in models["ncl_counter"]["views"][view]["windows"]}

    sessions = load_sessions(results)
    if not sessions:
        sys.exit(f"No sessions.csv found under {results}. Run stage1.py first.")

    marks, lines = {}, []
    last_dial = {}          # per view: (session key, that view's image, that view's geometry)
    for s in sessions:
        entry = {"key": s["key"], "camera": s["camera"], "session": s["session"], "start": s["start"],
                 "end": s["end"], "n_clips": len(s["clips"])}
        ref = pick_reference_clip(s["clips"])
        img = None
        if ref:
            name = f"refs/{s['camera']}_s{s['session']}.jpg"
            img = extract_frame(ref["path"], out_dir / name)
            entry.update(ref_clip=ref["path"], ref_time=ref["start_local"], ref_image=name)
        if img is None:
            entry.update(status="no_frame", meter=None, views={})
            marks[s["key"]] = entry
            lines.append(f"{s['key']:<22} {s['start'][:16]}  {len(s['clips']):>5} clips  no readable frame")
            continue
        views_new = split(img)

        # ---- dial meter: from the built in reference, then from the last accepted session
        dial_views, dial_checks = {}, {}
        ref_views = split(ref_imgs["shipping_dial"])
        for view in ("top", "bottom"):
            sources = [("reference", ref_views[view], models["shipping_dial"]["views"][view])]
            if view in last_dial:
                sources.append((f"session {last_dial[view][0]}", last_dial[view][1], last_dial[view][2]))
            for src_name, src_img, src_geom in sources:
                M, how, _ = locate(src_img, src_geom, views_new[view])
                if M is None:
                    dial_checks[view] = {"from": src_name, "match": how, "hubs_found": 0}
                    continue
                geom, chk = verify_dials(views_new[view], apply_transform(src_geom, M))
                dial_checks[view] = {"from": src_name, "match": how, **chk}
                if geom is not None:
                    dial_views[view] = geom
                    break

        if dial_views:
            status = "ok" if len(dial_views) == 2 else "ok_one_view"
            entry.update(meter="shipping_dial", status=status, views=dial_views, checks=dial_checks,
                         method="automatic")
            for view, geom in dial_views.items():
                last_dial[view] = (s["key"], views_new[view], geom)
        else:
            # ---- counter meter
            cnt_views, cnt_checks = {}, {}
            for view in ("top", "bottom"):
                M, how, score = locate(split(ref_imgs["ncl_counter"])[view], models["ncl_counter"]["views"][view],
                                       views_new[view])
                cnt_checks[view] = {"match": how}
                if M is not None and score >= MIN_TEMPLATE:
                    geom = apply_transform(models["ncl_counter"]["views"][view], M)
                    # verify: does the located window actually show number wheels like the reference?
                    ok = True
                    for w_new, w_ref in zip(geom["windows"], models["ncl_counter"]["views"][view]["windows"]):
                        like = counter_likeness(views_new[view], w_new, ref_strips[view][w_ref["name"]])
                        cnt_checks[view]["counter_likeness"] = round(like, 3)
                        ok &= like >= MIN_COUNTER_LIKENESS
                    if ok:
                        cnt_views[view] = geom
            if cnt_views:
                entry.update(meter="ncl_counter", status="counter", views=cnt_views,
                             checks={"dial_attempt": dial_checks, "counter": cnt_checks}, method="automatic")
            else:
                entry.update(meter=None, status="flagged", views={},
                             checks={"dial_attempt": dial_checks, "counter": cnt_checks}, method="automatic")

        marks[s["key"]] = entry
        hub_txt = ", ".join(f"{v}: {c.get('hubs_found', 0)}/6 hubs ({c.get('match', '')})"
                            for v, c in dial_checks.items())
        lines.append(f"{s['key']:<22} {s['start'][:16]}  {len(s['clips']):>5} clips  {entry['status']:<12} {hub_txt}")
        print(lines[-1], flush=True)

        if entry.get("views"):
            cv2.imwrite(str(out_dir / entry["ref_image"].replace(".jpg", "_marked.jpg")),
                        marked_image(img, entry), [cv2.IMWRITE_JPEG_QUALITY, 85])

    (out_dir / "marks.json").write_text(json.dumps({"sessions": marks}, indent=1))
    counts = {}
    for e in marks.values():
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    clip_counts = {}
    for e in marks.values():
        clip_counts[e["status"]] = clip_counts.get(e["status"], 0) + e["n_clips"]
    head = [f"Sessions: {len(marks)}  " + ", ".join(f"{k} {v}" for k, v in counts.items()),
            "Clips covered: " + ", ".join(f"{k} {v}" for k, v in clip_counts.items()), ""]
    (out_dir / "summary.txt").write_text("\n".join(head + lines) + "\n")
    print("\n".join(head))

    tiles = []
    for e in marks.values():
        p = out_dir / e.get("ref_image", "x")
        if not p.exists():
            continue
        im = marked_image(cv2.imread(str(p)), e) if e.get("views") else cv2.imread(str(p))
        if not e.get("views"):
            cv2.putText(im, f"{e['key']}  {e['status'].upper()}", (20, 60), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 255), 4)
        tiles.append(cv2.resize(im, (576, 648)))
    if tiles:
        while len(tiles) % 4:
            tiles.append(np.zeros_like(tiles[0]))
        grid = np.vstack([np.hstack(tiles[i:i + 4]) for i in range(0, len(tiles), 4)])
        cv2.imwrite(str(out_dir / "review.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"Wrote {out_dir}/marks.json, summary.txt, review.jpg")


if __name__ == "__main__":
    main()

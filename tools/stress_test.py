#!/usr/bin/env python3
"""
Stress test: how much do the readings change when the footage is worse, or a known reading is left out?

    python3 tools/stress_test.py --results ~/lamont/results --settings settings_april2026.json \
                                 --results ~/lamont/results_may --settings settings_may2026.json

Needs results folders where Stages 3 and/or 4 have already run (their caches are reused; nothing is decoded
again). Every test reruns the reading step on deliberately degraded data, writes into results/stress_<test>/,
compares with the normal run and with the known readings, and then deletes that folder again. The report is
written to <results>/stress_report.txt and printed.

Tests
  noise, contrast, blur, shift, scale   pictures made noisier, flatter, blurrier, moved, smaller (counter)
  noise, contrast, blur, rotate         dial ray profiles made noisier, flatter, smeared, turned (Shipping)
  dropview:top / dropview:bottom        one camera view blanked out (Shipping)
  drop                                  10% of the clips left out (missing files)
  leave out known reading N             that anchor used only as a check: shows how well the footage alone
                                        carries the reading to it
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

NCL_TESTS = ["noise:0.06", "contrast:0.45", "blur:1.3", "shift:5", "scale:0.93", "drop:0.1"]
SHIP_TESTS = ["noise:0.05", "contrast:0.5", "blur:1", "rotate:3", "dropview:top", "dropview:bottom", "drop:0.1"]


def parse(summary):
    if not summary.exists():
        return None
    txt = summary.read_text()
    m = re.search(r"Gas used over the period: ([\d,.\-]+) cu ft", txt)
    diffs = [(a, float(b)) for a, b in re.findall(r"^\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d):.*difference ([+\-][\d.]+) cu ft",
                                                  txt, re.M)]
    warn = "WARNING" in txt
    return {"total": float(m.group(1).replace(",", "")) if m else None, "diffs": diffs, "warn": warn}


def run(stage, results, settings, name, perturb=None, workers=4):
    env = dict(os.environ)
    env.pop("GM_PERTURB", None)
    if perturb:
        env["GM_PERTURB"] = perturb
    script = HERE / ("stage3_shipping.py" if stage == 3 else "stage4_counter.py")
    cmd = [sys.executable, str(script), str(results), "--workers", str(workers), "--out-name", name]
    if settings:
        cmd += ["--settings", str(settings)]
    p = subprocess.run(cmd, env=env, capture_output=True, text=True)
    fn = "shipping_summary.txt" if stage == 3 else "ncl_summary.txt"
    res = parse(results / name / fn)
    if res is None:
        tail = (p.stdout + p.stderr).strip().splitlines()[-1:] or ["(no output)"]
        res = {"total": None, "diffs": [], "warn": True, "error": tail[0][:160]}
    return res


def variants_leave_out(settings, meter):
    cfg = json.loads(Path(settings).read_text())
    kr = cfg["meters"][meter]["known_readings"]
    anchors = [i for i, k in enumerate(kr) if k.get("use") == "anchor"]
    out = []
    for i in anchors:
        c = json.loads(json.dumps(cfg))
        for j, k in enumerate(c["meters"][meter]["known_readings"]):
            if j == i:
                k["use"] = "check"
                k["source"] = "LEFT OUT: " + k.get("source", "")
        out.append((f"leave out known reading {kr[i]['time'][:16].replace('T', ' ')}", c))
    return out


def judge(base, res, tol_total, tol_check):
    if res.get("error") or res["total"] is None:
        return "FAILED"
    ok = base["total"] and abs(res["total"] - base["total"]) <= max(tol_total * abs(base["total"]), 100.0)
    ok = ok and all(abs(d) <= tol_check for _, d in res["diffs"])
    return "pass" if ok else "LOOK"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, action="append", required=True)
    ap.add_argument("--settings", type=Path, action="append", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--keep", action="store_true", help="keep the stress_<test> output folders")
    args = ap.parse_args()
    if len(args.results) != len(args.settings):
        sys.exit("Give one --settings for every --results.")
    all_lines = []
    for results, settings in zip(args.results, args.settings):
        results = results.expanduser().resolve()
        settings = settings if settings.is_absolute() else (Path.cwd() / settings)
        lines = [f"STRESS TEST  {results}  (settings {settings.name})", ""]
        for stage, meter, tests, tol_check, label in (
                (3, "shipping_dial", SHIP_TESTS, 250.0, "Shipping dial meter"),
                (4, "ncl_counter", NCL_TESTS, 150.0, "NCL counter meter")):
            if not (results / f"stage{stage}" / "cache").exists():
                continue
            print(f"{label} in {results} ...", flush=True)
            base = run(stage, results, settings, f"stress_base{stage}", workers=args.workers)
            if base.get("error") or base["total"] is None:
                lines += [f"{label}: the normal run did not produce results ({base.get('error', '')}); skipped", ""]
                continue
            lines += [f"{label}: normal run {base['total']:,.1f} cu ft; known readings "
                      + ", ".join(f"{t[5:16]} {d:+.0f}" for t, d in base["diffs"]), "",
                      f"  {'test':42s} {'gas used':>12s} {'change':>8s}  known readings (difference, cu ft)  verdict"]
            todo = [(t, t, None) for t in tests] + [(n, None, c) for n, c in variants_leave_out(settings, meter)]
            for name, pert, cfg in todo:
                tag = f"stress_{stage}_{re.sub(r'[^a-z0-9]+', '_', name.lower())}"
                sfile = None
                if cfg is not None:
                    sfile = Path(tempfile.mkstemp(suffix=".json")[1])
                    sfile.write_text(json.dumps(cfg))
                print(f"  {name} ...", flush=True)
                res = run(stage, results, sfile or settings, tag, perturb=pert, workers=args.workers)
                if sfile:
                    sfile.unlink()
                v = judge(base, res, 0.02 if stage == 3 else 0.01, tol_check)
                if res.get("error"):
                    lines.append(f"  {name:42s} {'-':>12s} {'-':>8s}  {res['error']}  {v}")
                else:
                    ch = 100 * (res["total"] - base["total"]) / max(abs(base["total"]), 1)
                    lines.append(f"  {name:42s} {res['total']:>12,.1f} {ch:>+7.2f}%  "
                                 + ", ".join(f"{d:+.0f}" for _, d in res["diffs"])
                                 + ("  [warning shown]" if res["warn"] else "") + f"  {v}")
                if not args.keep:
                    shutil.rmtree(results / tag, ignore_errors=True)
            if not args.keep:
                shutil.rmtree(results / f"stress_base{stage}", ignore_errors=True)
            lines += ["", f"  pass = gas used within {2 if stage == 3 else 1}% (or 100 cu ft) of the normal run and every known reading "
                      f"within {tol_check:g} cu ft; LOOK = check that line", ""]
        (results / "stress_report.txt").write_text("\n".join(lines) + "\n")
        all_lines += lines
    print("\n".join(all_lines))


if __name__ == "__main__":
    main()

"""
Run the whole gas meter pipeline on a folder of camera footage, with one command.

    python3 run_pipeline.py FOOTAGE_FOLDER [MORE_FOLDERS ...] --out RESULTS_FOLDER --settings SETTINGS.json --workers 8

  FOOTAGE_FOLDER  the camera folders with their .mp4 clips, or .tar / .zip archives of them, or folders holding
                  archives (read in place, nothing is unpacked). Any depth; first folder = camera. Give several
                  folders (for example on different hard drives) to process them together; nothing is copied
  RESULTS_FOLDER  where everything is written (rerunning reuses finished work)
  SETTINGS.json   known meter readings for this footage (see settings.py); optional

Stages
  1  inventory and quality checks of every clip                          (stage1.py)
  2  find the meter in every camera session, decide which meter it is    (stage2_auto.py)
  3  dial meters (Shipping): 1 second readings                           (stage3_shipping.py)
  4  number wheel counter meters (NCL): 1 second readings                (stage4_counter.py)
  Stages 3 and 4 run only for the meter types Stage 2 found.

At the end the files for the lab are collected in RESULTS_FOLDER/deliverables/<meter>/.

Options
  --from-stage N   start at stage N (earlier results must exist)
  --days ...       only these day folders (for a quick test), e.g. --days 2026-05-01
"""
import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

DELIVER = {
    "stage3": ("shipping", ["shipping_readings_1s.csv", "shipping_daily_summary.csv", "shipping_hourly.csv",
                            "shipping_firings.csv", "shipping_gaps.csv", "shipping_summary.txt",
                            "README_shipping_data.txt", "qc_pointer.jpg"]),
    "stage4": ("ncl", ["ncl_readings_1s.csv", "ncl_daily_summary.csv", "ncl_hourly.csv", "ncl_gaps.csv",
                       "ncl_summary.txt", "README_ncl_data.txt", "qc_counter.jpg"]),
}


def run(step, cmd, fatal=True):
    print(f"\n{'=' * 70}\n{step}\n  {' '.join(str(c) for c in cmd)}\n{'=' * 70}", flush=True)
    t0 = time.time()
    r = subprocess.run([str(c) for c in cmd])
    if r.returncode != 0 and not fatal:
        print(f"\nWARNING: {step} did not produce results (see the message above). Continuing.", flush=True)
        return False
    if r.returncode != 0:
        sys.exit(f"\n{step} failed (exit code {r.returncode}). Fix the problem above, then rerun with "
                 f"--from-stage to continue from this stage.")
    print(f"{step} finished in {(time.time() - t0) / 60:.1f} min", flush=True)
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("footage", type=Path, nargs="+")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--settings", type=Path, default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--from-stage", type=int, default=1, choices=[1, 2, 3, 4])
    ap.add_argument("--days", nargs="*")
    args = ap.parse_args()

    py = sys.executable
    footage = [f.expanduser().resolve() for f in args.footage]
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    settings = ["--settings", args.settings.expanduser().resolve()] if args.settings else []
    missing = [str(f) for f in footage if not f.exists()]
    if missing:
        sys.exit("Footage folder(s) not found (is the drive plugged in?): " + ", ".join(missing))
    if shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg is not installed or not on PATH (macOS: brew install ffmpeg).")

    t_all = time.time()
    if args.from_stage <= 1:
        cmd = [py, HERE / "stage1.py", *footage, "--out", out, "--workers", args.workers]
        if args.days:
            cmd += ["--days", *args.days]
        run("Stage 1: inventory and quality checks", cmd)
    if args.from_stage <= 2:
        run("Stage 2: find the meters", [py, HERE / "stage2_auto.py", out])

    marks_file = out / "stage2" / "marks.json"
    if not marks_file.exists():
        sys.exit("Stage 2 results are missing (stage2/marks.json).")
    sessions = json.loads(marks_file.read_text())["sessions"].values()
    has_dial = any(e.get("meter") == "shipping_dial" and str(e.get("status", "")).startswith("ok") for e in sessions)
    has_counter = any(e.get("meter") == "ncl_counter" and e.get("status") == "counter" for e in sessions)
    flagged = [e["key"] for e in sessions if e.get("status") == "flagged"]
    print(f"\nStage 2 found: {'dial meter' if has_dial else 'no dial meter'}, "
          f"{'counter meter' if has_counter else 'no counter meter'}"
          + (f"; {len(flagged)} session(s) flagged (meter not found): {', '.join(flagged)}" if flagged else ""))

    ran = []
    if args.from_stage <= 3 and has_dial:
        run("Stage 3: dial meter readings", [py, HERE / "stage3_shipping.py", out, "--workers", args.workers, *settings],
            fatal=False)
        ran.append("stage3")
    if args.from_stage <= 4 and has_counter:
        run("Stage 4: counter meter readings", [py, HERE / "stage4_counter.py", out, "--workers", args.workers, *settings],
            fatal=False)
        ran.append("stage4")
    if args.from_stage >= 3:          # collect whatever exists when resuming
        ran = [s for s in ("stage3", "stage4") if (out / s).exists()]

    # ---------------- collect the deliverables
    dl = out / "deliverables"
    for stage in ran:
        name, files = DELIVER[stage]
        if not (out / stage / files[0]).exists():
            continue                      # the stage ran but had nothing to write
        dst = dl / name
        dst.mkdir(parents=True, exist_ok=True)
        for fn in files:
            if (out / stage / fn).exists():
                shutil.copy2(out / stage / fn, dst / fn)
        if (out / stage / "plots").exists():
            shutil.copytree(out / stage / "plots", dst / "plots", dirs_exist_ok=True)
    # every read problem from every stage, in one file
    probs = []
    for src, label in ((out / "read_problems.csv", "stage 1"), (out / "stage3" / "read_problems.csv", "stage 3"),
                       (out / "stage4" / "read_problems.csv", "stage 4")):
        if src.exists():
            import csv as _csv
            with open(src) as fh:
                probs += [(label, r["file"], r["problem"]) for r in _csv.DictReader(fh)]
    dl.mkdir(parents=True, exist_ok=True)
    with open(dl / "read_problems.csv", "w") as fh:
        fh.write("stage,file,problem\n")
        for row in probs:
            fh.write(",".join('"' + str(x).replace('"', "'") + '"' for x in row) + "\n")
    print(f"\n{'=' * 70}\nDone in {(time.time() - t_all) / 60:.1f} min.")
    print(f"Files or clips with read problems: {len(probs)}" + (f" (see {dl / 'read_problems.csv'})" if probs else ""))
    for st, f_, pr in probs[:15]:
        print(f"  [{st}] {f_}: {pr}")
    if ran:
        print(f"Files for the lab: {dl}")
        for stage in ran:
            name = DELIVER[stage][0]
            summ = dl / name / f"{name}_summary.txt"
            if summ.exists():
                print(f"\n--- {name} ---")
                print("\n".join(summ.read_text().splitlines()[:16]))
    else:
        print("No meter readings were produced (Stage 2 found no verified meter). See stage2/summary.txt.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Self test: rerun the reading stages on footage that has already been processed once, and check the results
against the known readings in its settings file. Use it after changing the code.

    python3 tools/self_test.py --results ~/lamont/results --settings settings_april2026.json \
                               --results ~/lamont/results_may --settings settings_may2026.json

Takes a few minutes (the per clip caches are reused). Every meter with a cache is read again into
results/selftest_stage3 or selftest_stage4 (deleted afterwards unless --keep). PASS needs every known reading
inside the footage within the tolerance (Shipping 200 cu ft, NCL counter 100 cu ft: one count) and no warning
in the summary. Exit code 0 = all passed.
"""
import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stress_test import run  # noqa: E402

TOL = {3: 200.0, 4: 100.0}
NAMES = {3: "Shipping dial meter", 4: "NCL counter meter"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, action="append", required=True)
    ap.add_argument("--settings", type=Path, action="append", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    if len(args.results) != len(args.settings):
        sys.exit("Give one --settings for every --results.")
    all_ok, ran = True, 0
    for results, settings in zip(args.results, args.settings):
        results = results.expanduser().resolve()
        settings = settings.expanduser().resolve()
        for stage in (3, 4):
            if not (results / f"stage{stage}" / "cache").exists():
                continue
            ran += 1
            name = f"selftest_stage{stage}"
            res = run(stage, results, settings, name, workers=args.workers)
            problems = []
            if res.get("error") or res["total"] is None:
                problems.append(f"no result ({res.get('error', '')})")
            else:
                if not res["diffs"]:
                    problems.append("no known reading inside this footage to check against")
                problems += [f"{t}: {d:+.0f} cu ft" for t, d in res["diffs"] if abs(d) > TOL[stage]]
                if res["warn"]:
                    problems.append("warning in the summary")
            ok = not problems
            all_ok &= ok
            detail = ", ".join(f"{t[5:16]} {d:+.0f}" for t, d in res["diffs"])
            print(f"{'PASS' if ok else 'FAIL'}  {NAMES[stage]:20s} {results.name:20s} "
                  + (f"gas used {res['total']:,.1f} cu ft; known readings {detail}" if res["total"] is not None else "")
                  + ("" if ok else "  <- " + "; ".join(problems)), flush=True)
            if not args.keep:
                shutil.rmtree(results / name, ignore_errors=True)
    if not ran:
        sys.exit("Nothing to test: no stage3/stage4 cache in the results folders given.")
    print("ALL PASSED" if all_ok else "SOME TESTS FAILED")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()

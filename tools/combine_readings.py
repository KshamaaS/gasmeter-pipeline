#!/usr/bin/env python3
"""
Join the 1 second readings of one meter from several results folders (e.g. April and May) into one file.

    python3 tools/combine_readings.py ncl ~/lamont/results ~/lamont/results_may --out ~/lamont/ncl_combined

meter: ncl or shipping. Writes <out>/<meter>_readings_1s_combined.csv (every second from the first to the last
reading; seconds between two recordings are filled in a straight line and marked quality=gap) and
<out>/<meter>_daily_summary_combined.csv. Warns if the meter reading goes down where two recordings meet.
"""
import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

TZ = ZoneInfo("America/New_York")


def find(results, meter):
    for p in (results / "deliverables" / meter / f"{meter}_readings_1s.csv",
              results / ("stage4" if meter == "ncl" else "stage3") / f"{meter}_readings_1s.csv"):
        if p.exists():
            return p
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("meter", choices=["ncl", "shipping"])
    ap.add_argument("results", type=Path, nargs="+")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    parts = []
    for r in args.results:
        p = find(r.expanduser().resolve(), args.meter)
        if p is None:
            sys.exit(f"No {args.meter} readings in {r}")
        with open(p) as fh:
            rows = list(csv.DictReader(fh))
        t = np.array([datetime.fromisoformat(x["time_utc"]).timestamp() for x in rows])
        v = np.array([float(x["meter_reading_cuft"]) for x in rows])
        q = np.array([x.get("quality", "video") for x in rows])
        parts.append((t, v, q, p))
    parts.sort(key=lambda x: x[0][0])
    T, V, Q = [], [], []
    for i, (t, v, q, p) in enumerate(parts):
        if T:
            last_t, last_v = T[-1][-1], V[-1][-1]
            keep = t > last_t
            t, v, q = t[keep], v[keep], q[keep]
            if len(v) and v[0] < last_v - 100:                  # more than one whole count
                print(f"WARNING: the reading goes down by {last_v - v[0]:.1f} cu ft where {p} starts; check the known "
                      f"readings of the two recordings")
            if len(t) and t[0] - last_t > 1:
                gt = np.arange(last_t + 1, t[0])
                T.append(gt)
                V.append(np.interp(gt, [last_t, t[0]], [last_v, v[0]]))
                Q.append(np.full(len(gt), "gap"))
        T.append(t)
        V.append(v)
        Q.append(q)
    T, V, Q = np.concatenate(T), np.concatenate(V), np.concatenate(Q)
    V = np.maximum.accumulate(V)          # within one count the two recordings' straight lines can differ slightly
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    f1 = out / f"{args.meter}_readings_1s_combined.csv"
    with open(f1, "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["time_local", "time_utc", "meter_reading_cuft", "gas_used_this_second_cuft", "quality"])
        prev = V[0]
        for t, v, q in zip(T, V, Q):
            dt = datetime.fromtimestamp(float(t), timezone.utc)
            wr.writerow([dt.astimezone(TZ).isoformat(timespec="seconds"), dt.isoformat(timespec="seconds"),
                         f"{v:.1f}", f"{v - prev:.3f}", q])
            prev = v
    days = np.array([datetime.fromtimestamp(float(t), TZ).strftime("%Y-%m-%d") for t in T])
    f2 = out / f"{args.meter}_daily_summary_combined.csv"
    with open(f2, "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["date", "hours_covered", "gap_minutes", "gas_used_cuft", "reading_start", "reading_end"])
        for d in sorted(set(days)):
            m = np.where(days == d)[0]
            wr.writerow([d, f"{len(m) / 3600:.2f}", f"{np.sum(Q[m] == 'gap') / 60:.0f}",
                         f"{V[m[-1]] - V[m[0]]:.1f}", f"{V[m[0]]:.1f}", f"{V[m[-1]]:.1f}"])
    print(f"{len(T):,} seconds, {V[-1] - V[0]:,.1f} cu ft from {datetime.fromtimestamp(T[0], TZ):%Y-%m-%d %H:%M} to "
          f"{datetime.fromtimestamp(T[-1], TZ):%Y-%m-%d %H:%M}\nWrote {f1}\nWrote {f2}")


if __name__ == "__main__":
    main()

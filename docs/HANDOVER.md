# Handover, December 2026

State of the project when it was handed over to the lab.

## Results

| Recording | Meter | Period (New York time) | Gas used | Checks against independent readings |
|---|---|---|---|---|
| April 2026 | Shipping dial | 22 Apr 10:00 to 29 Apr 09:48 | 21,085.1 cu ft | +22, +120, +0 cu ft (3 pilot readings) |
| April 2026 | NCL counter | 30 Apr 14:02 to 20:00 | 2,174.6 cu ft | +1 cu ft (pilot reading) |
| May 2026 | NCL counter | 30 Apr 20:00 to 6 May 10:42 | 63,375.5 cu ft | within 45 cu ft at all 6 checks (counter read by eye) |
| April + May | NCL counter, joined | 30 Apr 14:02 to 6 May 10:42 | 65,540.4 cu ft | the two recordings meet at the same count (71394) |

The NCL April figure replaces the earlier 2,149.1 cu ft (sent before the NCL reader was rebuilt); the difference
is within one count of the counter.

## Where everything is

On the RC_Other drive, `gasmeter_final/`, produced by one run from scratch with this code
(`tools/run_all_and_check.sh`, 22 December 2026, 7 h 10 min):

```
gasmeter_final/
  results_april/            April footage, all stages; files for the lab in deliverables/shipping and deliverables/ncl
  results_may/              May footage, all stages; files for the lab in deliverables/ncl
  ncl_combined/             NCL readings, April and May joined (1 second file and daily summary)
  report/                   logs of the run, self test, stress test, summaries and check sheets
```

The Shipping part of `results_april` was rerun after the fog handling was improved (same total, same checks).

Footage:

| Footage | Location |
|---|---|
| April 2026, cameras 1 and 2 (`CH4IMNY_Camera`, `CH4IMNY_Camera_2`) | the lab's own copy (processed from a copy at `~/lamont/data/` on the RA's laptop) |
| May 2026 (`2026-05-01.tar` to `2026-05-06.tar`) | the PI's RC_Other drive, read in place from the archives |

Settings files with every known reading used: `settings_april2026.json`, `settings_may2026.json` (in the code).

## Validation done

* Self test: all three readings pass (`report/self_test.txt`).
* Stress test: every test passes for both meters, including each Shipping anchor left out in turn
  (`report/stress_test.txt` and the later Shipping rerun).
* Method and numbers: [HOW_IT_WORKS.md](HOW_IT_WORKS.md#validation-december-2026).

## Open points

* `2026-05-04.tar` on RC_Other is incomplete (ends part way through 4 May). A complete copy would fill those
  hours of the May NCL record. The PI has been told.
* Archive Utility left partial folders `2026-05-01`, `02`, `05`, `06` on RC_Other from an earlier attempt to
  unpack; they are not used and can be deleted.
* The May archives show only the NCL counter (Stage 2 found no Shipping meter in them).
* Ideas for later: read the second NCL blue wheel where the screw glare allows; use the settings file's time zone
  instead of the fixed New York time zone; test on Windows.

## For a new recording

[NEW_METER.md](NEW_METER.md), first section: write a settings file, run, check.

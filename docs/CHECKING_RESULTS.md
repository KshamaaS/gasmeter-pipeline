# Checking a run

Every run checks itself and says where it is unsure. Read these in order.

## 1. The summary (`deliverables/<meter>/<meter>_summary.txt`)

* **Known readings / checks**: every reading from the settings file inside the footage, with the difference
  from the pipeline's reading. This is the main evidence.
  * Shipping: differences of tens of cu ft are normal inside video; up to about 150 cu ft for a check inside a gap.
  * NCL: within 50 cu ft for readings taken by eye from the counter (they are whole counts only), within a few
    cu ft for exact readings.
  * A difference of a round 1,000 or 10,000 cu ft means a wrong digit in one of the known readings.
* **WARNING lines** (at the top) mean a result should not be used as it is:
  * NCL: "wheel(s) ... often do not look like the digits read": the pictures do not support the reading. Look at
    `qc_counter.jpg`.
  * NCL: "for wheel(s) ... the stored digit shapes mostly suggest other digits": the digits that never change may
    be wrong. Add one known reading to the settings file and rerun from stage 4.
* **CHECK lines** mark places that are less certain but usually right:
  * NCL: "CHECK <time> to <time>: most pictures do not clearly show the decoded digits", typically a camera slip
    or glare for some minutes. Those seconds have `quality = check` in the readings.
  * Shipping gaps marked `(CHECK)`: the slow dials were hidden or gave an impossible amount, so the gas across the
    gap was estimated from the flow around it. Add a known reading on each side if the gap matters.
  * Shipping "no slow dial reading anywhere nearby; assumed 0 (CHECK)": no estimate was possible at all.
* **Per session lines (Shipping)**: the share of usable frames per camera session. A session far below 90% had
  fog, glare, darkness or something in front of the camera.
* **"pictures that show the decoded digit" (NCL)**: for each wheel, how often its picture best matches the digit
  read, in daylight and in the dark. Typical: about 95 to 100% in daylight, 70 to 85% at night (infrared pictures
  are blurrier; the reading still uses all wheels and the meter's rules together). Much lower values come with a
  WARNING.

## 2. The check sheets

* `qc_counter.jpg` (NCL): 48 counter pictures through the period with the reading written above each. Read a few
  counters by eye and compare. The number shown is the whole count; a picture taken just as a wheel turns can
  differ by one.
* `qc_pointer.jpg` (Shipping): test dial pictures with the detected pointer drawn on. The line should lie on the
  pointer.
* `plots/`: a steadily rising reading, no steps at gaps, and daily totals in line with the weather.

## 3. Read problems

`deliverables/read_problems.csv` lists damaged or missing files. A handful of clips with a few undecodable
frames is normal for WYZE footage. An archive that "ends unexpectedly" is incomplete: get a complete copy if the
missing hours matter.

## 4. Self test (after changing the code)

```
python3 tools/self_test.py --results ~/lamont/results_april --settings settings_april2026.json \
                           --results ~/lamont/results_may --settings settings_may2026.json
```

Reruns the reading stages on results folders processed before (caches reused, a few minutes) and checks every
known reading: Shipping within 200 cu ft, NCL within 100 cu ft, and no WARNING. Prints PASS or FAIL per meter and
recording; exit code 0 if everything passed. Nothing in the results folders is changed. Run it before committing
any change to the reading code.

## 5. Stress test (how robust the readings are)

```
python3 tools/stress_test.py --results ~/lamont/results_april --settings settings_april2026.json \
                             --results ~/lamont/results_may --settings settings_may2026.json
```

Reruns the reading stages on deliberately degraded data and compares with the normal run (about an hour for
April and May together). Writes `stress_report.txt` in each results folder.

| Test | What it simulates |
|---|---|
| `noise` | grainier video |
| `contrast` | flatter, darker pictures |
| `blur` | out of focus or smeared pointers |
| `shift`, `scale` (NCL) | the camera moved a little, or is a little further away |
| `rotate` (Shipping) | a slightly different camera angle on the dial |
| `dropview:top`, `dropview:bottom` (Shipping) | one camera view blocked |
| `drop` | 10% of the clips missing |
| `leave out known reading` | each anchor in turn used only as a check: how well the footage alone carries the reading to it |

`pass` means gas used within 2% (Shipping) or 1% (NCL), or within 100 cu ft, of the normal run, and every known
reading within 250 cu ft (Shipping) or 150 cu ft (NCL). `LOOK` means look at that line. The test hooks
(`perturb.py`) only act inside the stress test; normal runs never use them.

## 6. Full check from scratch

`tools/run_all_and_check.sh FOLDER` runs everything on the April and May 2026 footage into an empty folder, then
the self test, the stress test and the joined NCL file, and collects logs and reports in `FOLDER/report/`. It takes
7 to 8 hours and keeps a Mac awake while it runs. Edit the footage paths at the top of the script for another
computer. This is the test to repeat before publishing results from changed code.

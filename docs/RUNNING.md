# Running the pipeline

## The one command

```
python3 run_pipeline.py FOOTAGE [MORE_FOOTAGE ...] --out RESULTS --settings SETTINGS.json --workers 8
```

| Argument | Meaning |
|---|---|
| `FOOTAGE` | one or more of: camera folders with `.mp4` clips, `.tar` or `.zip` archives of them, folders holding archives, or archive files given directly (wildcards work). Folders on different drives can be combined. |
| `--out RESULTS` | where everything is written. Use a new folder for a new recording. Rerunning into the same folder reuses finished work. |
| `--settings SETTINGS.json` | the known readings for this footage ([SETTINGS.md](SETTINGS.md)). Optional, but without it the output is gas used since the start, not the meter's own reading. |
| `--workers N` | how many clips are decoded at once. Use the number of CPU cores, or a little less to keep the computer usable. Default 4. |
| `--from-stage N` | start at stage N (1 to 4); the earlier stages must have run in this results folder. |
| `--days 2026-04-22 ...` | only these day folders, for a quick test. |

What happens:

1. **Stage 1** lists every clip and checks it (readable, frozen, dark, camera moved, blocked view).
2. **Stage 2** finds the meter in every camera session and decides which meter it is.
3. **Stage 3** reads the Shipping dial meter, if Stage 2 found it.
4. **Stage 4** reads the NCL counter meter, if Stage 2 found it.
5. The files for the lab are copied to `RESULTS/deliverables/<meter>/`, and every clip or file that could not be
   read is listed in `RESULTS/deliverables/read_problems.csv`.

The end of the output prints the first lines of each meter's summary.

## Examples

Footage on the computer (April 2026, both cameras):

```
python3 run_pipeline.py ~/lamont/data/CH4IMNY_Camera ~/lamont/data/CH4IMNY_Camera_2 \
        --out ~/lamont/results_april --settings settings_april2026.json --workers 8
```

Archives on an external drive (May 2026), results written to the same drive:

```
python3 run_pipeline.py /Volumes/RC_Other/2026-05-0*.tar \
        --out /Volumes/RC_Other/results_may --settings settings_may2026.json --workers 8
```

Quick test on one day before a long run:

```
python3 run_pipeline.py ~/lamont/data/CH4IMNY_Camera --out ~/lamont/test --days 2026-04-22 --workers 4
```

## Footage layout

The pipeline expects WYZE "allday" clips, named by their start time and length:

```
<start, milliseconds since 1970 UTC>-<length, milliseconds>-allday.mp4
e.g. 1776866378470-60000-allday.mp4
```

**Never rename clips**: the name is where the start time comes from. Day folders (`2026-04-22`) are UTC dates,
so a folder can start at 20:00 New York time on the previous day; the pipeline uses the file names, not the
folders. Any folder depth works. The camera name is taken from the folders: the first folder under the footage
folder you give, or the footage folder itself.

Archives (`.tar`, `.zip`) are read in place: nothing is unpacked, so no extra disk space is needed. Damaged or
incomplete archives are read as far as possible; what is missing is listed in `read_problems.csv`. A clip that
appears twice (for example in an archive and in an unpacked copy) is used once.

## Run times

Measured on a MacBook with `--workers 8`, footage on an external USB drive:

| Footage | Stages 1 to 4 from scratch |
|---|---|
| April 2026: 2 cameras, 22 to 30 April, Shipping and NCL | about 3 h 15 min |
| May 2026: 6 daily archives, NCL | about 2 h 50 min |
| Rerun of stage 3 or 4 only (`--from-stage 3`, caches reused) | 1 to 10 min |

Most of the time goes into decoding video once. Everything decoded is cached in the results folder, so changing
the settings file and rerunning `--from-stage 3` takes minutes.

## Long runs

* Keep the computer plugged in and awake. On macOS prefix the command with `caffeinate -i`, and keep a laptop's
  lid open (closing it can still put it to sleep).
* Keep external drives connected for the whole run.
* If a run stops (crash, power, unplugged drive), run **the same command again**: finished clips are skipped and
  it continues where it stopped.
* To start a stage over completely, delete its folder in the results (`stage3/`, `stage4/`) or, for Stage 1, add
  `--redo` when running `stage1.py` directly.

## Rerunning one stage

After changing the settings file (a new known reading, for example), only the reading stages need to run again:

```
python3 run_pipeline.py FOOTAGE --out RESULTS --settings SETTINGS.json --from-stage 3
```

The footage paths are still needed (to check they exist), but no video is decoded again unless clips are new.

## Running the stages one by one

Each stage is also a script of its own, useful when changing the code:

```
python3 stage1.py FOOTAGE --out RESULTS --workers 8 [--days ...] [--redo]
python3 stage2_auto.py RESULTS
python3 stage3_shipping.py RESULTS --workers 8 --settings SETTINGS.json
python3 stage4_counter.py RESULTS --workers 8 --settings SETTINGS.json
```

Extra options:

| Script | Option | Use |
|---|---|---|
| `stage3_shipping.py`, `stage4_counter.py` | `--out-name NAME` | write the outputs to `RESULTS/NAME` instead of `stage3` / `stage4` (the cache is shared) |
| `stage3_shipping.py` | `--anchor-time T --anchor-reading R` | try a known reading without editing the settings file |
| `stage4_counter.py` | `--save-library FILE` | save the NCL digit shapes learned from this footage ([NEW_METER.md](NEW_METER.md)) |
| `stage4_counter.py` | `S4_DEBUG=1` before the command | print extra detail while reading |

If Stage 2 cannot find the meter in a session it marks it `flagged` and the reading stages skip it. The manual
tool `python3 stage2_mark.py RESULTS` lets you mark such a session by clicking, then rerun from stage 3.

## Joining recordings

To get one continuous file for a meter recorded in several batches (for example the NCL meter in April and May):

```
python3 tools/combine_readings.py ncl ~/lamont/results_april ~/lamont/results_may --out ~/lamont/ncl_combined
```

It writes `ncl_readings_1s_combined.csv` and `ncl_daily_summary_combined.csv`, fills the seconds between
recordings with a straight line (marked `gap`), and warns if the reading goes down where two recordings meet,
which means the known readings of the two recordings disagree.

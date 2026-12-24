# Gas meter readings from webcam video

Automated pipeline that turns WYZE webcam footage of gas meters into **1 second meter readings**, built for the
Atmospheric Chemistry Lab (Prof. Róisín Commane), Lamont Doherty Earth Observatory, Columbia University.

It reads two meter types from video, with no manual marking:

| Meter | Type | What is read | Resolution |
|---|---|---|---|
| Shipping building meter | 6 pointer dials | the 5 cu ft "FIVE FEET" test dial, twice a second; the slow dials across gaps in the video | about 0.1 cu ft |
| NCL Roots meter | number wheel counter (5 white wheels + 2 blue decimal wheels) | the whole number on the white wheels every 5 s; the first blue wheel in daylight | 100 cu ft (10 cu ft in daylight), timed to about 2.5 s |

One command takes footage folders, hard drives or `.tar` / `.zip` archives (read in place, nothing is unpacked)
and writes readings, daily and hourly totals, gaps, plots and visual check sheets for each meter it finds.

```
python3 run_pipeline.py FOOTAGE [MORE_FOOTAGE ...] --out RESULTS --settings SETTINGS.json --workers 8
```

## Documentation

| | |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | installing everything on a new computer |
| [docs/RUNNING.md](docs/RUNNING.md) | running the pipeline: commands, footage locations, resuming, run times |
| [docs/SETTINGS.md](docs/SETTINGS.md) | the settings file for each recording: known readings, anchors and checks |
| [docs/OUTPUTS.md](docs/OUTPUTS.md) | every output file and column |
| [docs/CHECKING_RESULTS.md](docs/CHECKING_RESULTS.md) | judging a run: summaries, CHECK and WARNING lines, check sheets, self test, stress test |
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | the method, stage by stage (for papers and for changing the code) |
| [docs/LIMITATIONS.md](docs/LIMITATIONS.md) | what it cannot do, known weak spots, accuracy |
| [docs/NEW_METER.md](docs/NEW_METER.md) | a new camera position, a new recording, or a new meter |
| [docs/HANDOVER.md](docs/HANDOVER.md) | state of the project at handover (December 2026): results, validation, where everything is |

## Quick start

```
brew install ffmpeg                      # macOS; see docs/SETUP.md for other systems
pip3 install -r requirements.txt
python3 run_pipeline.py ~/lamont/data/CH4IMNY_Camera ~/lamont/data/CH4IMNY_Camera_2 \
        --out ~/lamont/results_april --settings settings_april2026.json --workers 8
```

The files for the lab end up in `RESULTS/deliverables/<meter>/`. Open `<meter>_summary.txt` first: it lists the
total, every gap, and how the readings compare with the known readings in the settings file.

## Repository layout

```
run_pipeline.py        one command for everything (stages 1 to 4, then collects the deliverables)
stage1.py              stage 1: inventory and quality checks of every clip
stage2_auto.py         stage 2: finds the meter in every camera session (no clicking)
stage2_mark.py         manual marking tool (fallback), and helpers used by stage 2
stage3_shipping.py     stage 3: dial meter (Shipping) readings
window_readings.py     dial reading functions used by stage 3
stage4_counter.py      stage 4: number wheel counter (NCL) readings
counter_reader.py      digit matching and whole number decoding used by stage 4
clipsource.py          reads clips from folders, .tar and .zip archives in place
settings.py            loads the settings file of a recording
perturb.py             test hooks used by tools/stress_test.py (inactive in normal runs)
meter_models.json      where each meter sits in a reference picture (used by stage 2)
meters.json            meter definitions: dials, gas per turn, wheels, place values
refs/                  reference pictures of each meter, and the NCL digit shapes (ncl_counter_digits.npz)
settings_april2026.json, settings_may2026.json   known readings for the two recordings processed so far
tools/
  run_all_and_check.sh full check from scratch: both recordings, self test, stress test (overnight)
  self_test.py         quick check against the known readings after changing code (minutes)
  stress_test.py       how much the readings move when the footage is degraded
  combine_readings.py  joins the readings of one meter from several recordings into one file
docs/                  documentation
```

## Requirements

Python 3.9 or newer, ffmpeg and ffprobe on the PATH, and the packages in `requirements.txt` (OpenCV, NumPy,
Matplotlib). Tested on macOS (Apple silicon) with Python 3.13.

# Outputs

Everything goes into the results folder given with `--out`. The files meant for the lab are copied into
`deliverables/`; everything else is working material.

```
RESULTS/
  deliverables/
    shipping/            Shipping dial meter (if found)
    ncl/                 NCL counter meter (if found)
    read_problems.csv    every file or clip that could not be read, from every stage
  <camera>/              stage 1, one folder per camera
  stage2/                stage 2
  stage3/                stage 3 (Shipping), including cache/
  stage4/                stage 4 (NCL), including cache/
  read_problems.csv      stage 1 problems (also in deliverables/)
```

Times are New York local time with the UTC offset (`2026-05-01T10:02:06-04:00`); files with a `time_utc` column
also give UTC. Gas is in cubic feet (cu ft), as shown by the meters.

## Deliverables: Shipping dial meter (`deliverables/shipping/`)

| File | Contents |
|---|---|
| `shipping_readings_1s.csv` | one row per second |
| `shipping_daily_summary.csv` | one row per day |
| `shipping_hourly.csv` | gas used per hour |
| `shipping_firings.csv` | every burner firing |
| `shipping_gaps.csv` | every stretch without usable video, and the gas used across it |
| `shipping_summary.txt` | totals, anchors, checks against known readings, every gap and how it was estimated, per session quality |
| `README_shipping_data.txt` | column definitions and accuracy, written for the people receiving the data |
| `qc_pointer.jpg` | test dial pictures across the period with the detected pointer drawn on, for a visual check |
| `plots/` | `overview_week.png` and `day_<date>.png` |

`shipping_readings_1s.csv`:

| Column | Meaning |
|---|---|
| `time_local`, `time_utc` | the second |
| `meter_reading_cuft` | the meter's register reading (temperature compensated cu ft at 60 F, as labelled on the index). If the settings file has no anchor inside the footage: gas used since the start. |
| `gas_used_this_second_cuft` | change since the previous second; blank in gaps. Noisy one second at a time: use the flow for rates. |
| `flow_cuft_per_min` | flow over a 10 second window; blank where the window touches a gap |
| `quality` | `measured`: read from video within 1 s. `interpolated`: between readings 1 to 12 s apart. `bridged`: a short blocked stretch filled from the flow either side. `gap`: no usable video; a straight line between the ends, total from the slow dials (see `shipping_gaps.csv`). |
| `segment` | number of the continuous stretch of video the second belongs to |

`shipping_daily_summary.csv`: `date`, `hours_covered`, `measured_percent`, `gap_minutes`, `gas_used_cuft`,
`firings`, `burner_on_hours`, `mean_firing_rate_cuft_per_min`, `reading_start`, `reading_end`.

`shipping_hourly.csv`: `hour_local`, `gas_used_cuft`, `measured_percent`.

`shipping_firings.csv`: `firing`, `start_local`, `end_local`, `duration_s`, `gas_used_cuft`,
`mean_rate_cuft_per_min`. A firing is a period where the test dial turns steadily (the burner is on).

`shipping_gaps.csv`: `gap_start_local`, `gap_end_local`, `minutes`, `gas_used_across_gap_cuft`, `method`. The
method says how the gas was found: from the test dial (burner off on both sides), from the slow dials, from the
slow dials shared over several gaps (when fog or glare hid them at some ends), or from the flow rate around the
gap where the slow dials gave an impossible amount. Methods marked `(CHECK)` are the less certain ones
([CHECKING_RESULTS.md](CHECKING_RESULTS.md)). "adjusted ... to fit the readings at ..." means the gas was
corrected so the totals agree between two anchors.

## Deliverables: NCL counter meter (`deliverables/ncl/`)

| File | Contents |
|---|---|
| `ncl_readings_1s.csv` | one row per second |
| `ncl_daily_summary.csv` | one row per day |
| `ncl_hourly.csv` | gas used per hour |
| `ncl_gaps.csv` | every gap in the video and the gas used across it |
| `ncl_summary.txt` | totals, how the reading was made, how well the pictures agree with it, checks, gaps |
| `README_ncl_data.txt` | column definitions and method, written for the people receiving the data |
| `qc_counter.jpg` | counter pictures through the period with the reading drawn on, for a visual check |
| `plots/` | `overview.png` and `day_<date>.png` |

`ncl_readings_1s.csv`:

| Column | Meaning |
|---|---|
| `time_local`, `time_utc` | the second |
| `meter_reading_cuft` | the meter reading in cu ft (the number on the counter times 100) |
| `counter_shown` | the whole number on the white wheels at that second |
| `gas_used_this_second_cuft` | change since the previous second; blank in gaps |
| `flow_cuft_per_min` | flow over 5 minutes; blank where the window touches a gap. At low flow one count (100 cu ft) takes several minutes, so use 30 minutes or longer for rates. |
| `quality` | `video`: read from the video. `check`: the pictures there do not clearly show the digits (see the summary). `gap`: no usable video. |
| `segment` | number of the continuous stretch of video |

The reading passes each count (and each 10 cu ft step where the blue wheel is read) at the moment the wheel turns,
and is a straight line in between.

`ncl_daily_summary.csv`: `date`, `hours_covered`, `video_percent`, `gap_minutes`, `gas_used_cuft`,
`mean_flow_cuft_per_min`, `reading_start`, `reading_end`.

`ncl_hourly.csv`: `hour_local`, `gas_used_cuft`, `video_percent`.

`ncl_gaps.csv`: `gap_start_local`, `gap_end_local`, `minutes`, `gas_used_across_gap_cuft`, `method`.

## `deliverables/read_problems.csv`

`stage`, `file`, `problem`: every archive, clip or file that could not be read completely, for example an archive
cut off part way, a clip where only part of the frames decode, or a clip with no frames. Readings continue
around them; the missing time shows up as gaps.

## Stage 1 (`RESULTS/<camera>/`)

| File | Contents |
|---|---|
| `clips.csv` | one row per clip: start time, gap before it, length, flags, and per camera view brightness, colour, sharpness, motion and camera shift. The master index for the later stages. |
| `gaps.csv` | missing footage longer than 90 s |
| `sessions.csv` | periods with no camera move; the meter is located once per session in stage 2 |
| `daylight.csv` | per day, when the scene brightens and darkens compared with sunrise and sunset (a check on the clock) |
| `summary.txt` | totals, coverage, flag counts |
| `frames/` | one sample frame per hour |
| `_cache.jsonl` | raw per clip results, used for resuming |

Clip flags in `clips.csv`: `unreadable`, `no_timestamp`, `partial_decode` (under the decode limit),
`minor_corruption` (a few damaged frames), `odd_length`, `no_frames`, `frozen_video`, and per view
(`top:` / `bottom:`) `blurry`, `occlusion_or_motion`, `camera_moved_in_clip`, `camera_moved_or_blocked`.

## Stage 2 (`RESULTS/stage2/`)

| File | Contents |
|---|---|
| `marks.json` | per camera session: which meter, status, and where the dials or counter wheels are in each view |
| `refs/<camera>_s<N>.jpg` and `_marked.jpg` | the frame used for each session, and the same with what was found drawn on |
| `review.jpg` | all sessions side by side, for a quick look |
| `summary.txt` | one line per session |

Session status: `ok` (dial meter found and verified in both views), `ok_one_view`, `counter` (NCL counter
located and verified), `flagged` (nothing could be verified; skipped by the reading stages), `no_frame`.

## Stages 3 and 4 (`RESULTS/stage3/`, `RESULTS/stage4/`)

The same files as the deliverables, plus `cache/` (per clip measurements, so reruns take minutes) and
`read_problems.csv` for that stage. The caches can be deleted to save space once a recording is final; a rerun
then decodes the video again.

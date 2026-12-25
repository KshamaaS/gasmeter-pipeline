# Limitations and accuracy

## Accuracy

| | Shipping dial meter | NCL counter meter |
|---|---|---|
| Within continuous video | about 0.1 cu ft at any second | one count (100 cu ft); 10 cu ft in daylight where the blue wheel is read |
| Timing of a step | 0.5 s (2 frames per second) | about 2.5 s (one picture every 5 s) |
| Across a gap, dials or wheels visible at both ends | 10 to 20 cu ft | read on both sides: exact to the count |
| Across a gap, hidden at the ends (fog, glare) | up to several hundred cu ft over an hour; marked CHECK | not applicable |
| Totals over days | within a few hundred cu ft between anchors | within one count |

Flow rates: Shipping, use 10 s or longer; NCL, use 30 minutes or longer (at low flow one count takes several
minutes, so shorter windows show steps).

## Known weak spots

* **Fog and glare on the Shipping slow dials.** Across a gap the gas used comes from the 1,000 and 10,000 cu ft
  dials. At dawn on 23 April 2026 fog hid them for about an hour; without both anchors the reading drifted by
  about 140 cu ft (500 cu ft before this was handled). Such gaps are marked CHECK. A known reading on each side
  of a long gap removes the error.
* **NCL at night.** In infrared the blue wheels are invisible and the white digits are blurry: night readings
  are whole counts only, and about 75% of night pictures clearly show the decoded digit (95 to 100% in daylight).
  The whole number decoding still gets them right (about half of the 48 May check pictures are at night), but a night camera
  slip can produce a short CHECK stretch (for example 3 May 22:12 to 22:37).
* **NCL digits that never change.** The highest wheels do not move during a recording, so their digits are read
  only by matching shapes. With the stored digit shapes this has worked with no known reading at all, but one
  anchor per recording makes it certain; the summary warns if the shapes disagree.
* **One camera view.** Shipping can be read from one view if the other is blocked; NCL uses only views that show
  the counter in at least 90% of the sessions.
* **Gap filling limits.** The NCL reading may rise across a gap by at most the maximum flow times the gap length,
  rounded up to whole counts. A short gap can therefore be given up to 2 counts more than the meter could pass
  (seen once in May: 213 cu ft across 2 minutes); daily totals are not affected.

## What it does not do

* **Other meters or cameras** are not recognised without a reference picture ([NEW_METER.md](NEW_METER.md)).
  Stage 2 flags sessions it cannot verify instead of guessing. Example: the December 2026 footage of meter
  3377610 with an Eagle Research electronic corrector is flagged; its LCD is unlit and barely legible on video, and
  its blue light is a 1 second heartbeat, not a gas pulse.
* **Time zone**: times are converted to New York local time throughout (`America/New_York` is set in the code;
  the settings file's `timezone` is not used yet). Footage from elsewhere needs that constant changed in
  `stage1.py` (`LOCAL_TZ`), `window_readings.py` (`TZ`, used by stages 3 and 4) and `tools/combine_readings.py`.
* **File names**: clips must keep their WYZE names (start time in milliseconds and length). Renamed clips get no
  timestamp and are flagged `no_timestamp`.
* **Clock errors** of the camera are not corrected; Stage 1's `daylight.csv` shows whether the clock looks right
  against sunrise and sunset.
* **Pressure and temperature** corrections are not applied: the Shipping index is already temperature compensated
  (labelled at 60 F); the NCL readings are as shown on the counter.
* **Windows** has not been tested.

## Data issues found so far

* `2026-05-04.tar` (May, on the RC_Other drive) is incomplete: it ends after 1,301 files, part way through 4 May,
  and its last clip is cut off. The missing hours are gaps in the May NCL readings.
* WYZE clips sometimes have a few frames that do not decode (`minor_corruption`, `partial_decode`). They are
  read around and listed in `read_problems.csv`.

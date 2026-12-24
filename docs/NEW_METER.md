# New footage, a moved camera, or a new meter

## New footage of the same meters (the usual case)

Nothing in the code needs to change.

1. Write a settings file for the recording ([SETTINGS.md](SETTINGS.md)): copy `settings_may2026.json`, change
   `recording`, and replace the known readings with ones for the new period (at least one anchor, a few checks).
2. Run the pipeline into a new results folder ([RUNNING.md](RUNNING.md)).
3. Check the summary and the check sheets ([CHECKING_RESULTS.md](CHECKING_RESULTS.md)).

## The camera was moved or zoomed

Stage 2 finds the meter anew in every camera session (every period between camera moves), so ordinary moves are
handled. Look at `stage2/review.jpg` after the run: every session should show the dials or the counter outlined
correctly. If a session is `flagged`:

* mark it by hand: `python3 stage2_mark.py RESULTS` (click the meter, then the dial centres or the wheel corners
  as the window explains), then rerun with `--from-stage 3`;
* if the new view looks very different from the reference pictures (other angle, other camera), replace the
  reference: see "a new meter" below, steps 1 and 2.

## A new meter

The code supports the two meter types it was built for: a pointer dial index with a 5 cu ft test dial (like the
Shipping meter) and a number wheel counter (like the NCL meter). A new meter of one of these kinds needs:

1. **A reference picture** in `refs/`: one full frame from the camera, in daylight, meter clearly visible.
2. **An entry in `meter_models.json`**: the reference picture and, per camera view, where the meter is in it
   (dial centres for a dial meter, the four corners of the row of wheels for a counter). The quickest way to get
   these coordinates is to mark one session with `stage2_mark.py` and copy them from `stage2/marks.json`.
3. **An entry in `meters.json`**: for a dial meter, each dial's gas per turn and direction of rotation; for a
   counter, the number of wheels, how many are decimal wheels, and the place values.
4. **Settings**: add the meter's known readings and maximum flow to the settings file. A different counter also
   needs its `cuft_per_count`.

Note that the stage scripts refer to the two meters by name (`shipping_dial`, `ncl_counter`); a third meter of the
same kind means reusing one of those names in a separate results folder, or adding the new name where they are
used in `run_pipeline.py`, `stage2_auto.py`, `settings.py` and the reading stage.

### Digit shapes for a new counter

Stage 4 reads counters by matching stored digit shapes (`refs/<meter>_digits.npz`). For a counter without such a
file:

1. Put known readings into the settings file that together show **all ten digits** on the white wheels, ideally
   in daylight and at night. Readings written down from the video are fine (see [SETTINGS.md](SETTINGS.md)).
   For the NCL meter, the seven May 2026 readings were enough.
2. Run Stage 4 once with `--save-library`:
   ```
   python3 stage4_counter.py RESULTS --settings SETTINGS.json --save-library refs/<meter>_digits.npz
   ```
   It builds the digit shapes from the known readings, adapts them to all the footage and saves them.
3. Check the summary and `qc_counter.jpg` carefully, then keep the file in `refs/` (commit it). Later runs use
   it automatically, and running again with `--save-library` on more footage adds that footage's shapes.

The NCL library (`refs/ncl_counter_digits.npz`) was made this way from the April and May 2026 footage.

## Changing the code

Before committing a change to the reading code, run the self test ([CHECKING_RESULTS.md](CHECKING_RESULTS.md)) on
the April and May results; for larger changes run the stress test, and before publishing new results run the full
check from scratch (`tools/run_all_and_check.sh`).

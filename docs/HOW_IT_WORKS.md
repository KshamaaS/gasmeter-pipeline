# How it works

This describes the method stage by stage, for a methods section and for anyone changing the code. File and
function names are given so each step can be found.

## Footage

Two WYZE webcams record continuously in one minute clips (`<start epoch ms>-<length ms>-allday.mp4`,
2304 x 1296 pixels, two camera views stacked: "top" and "bottom"). The clip start comes from the file name.
Clips can be read from folders or straight from `.tar` / `.zip` archives: `clipsource.py` lists archive members
with their byte offsets once (cached), and ffmpeg reads each clip from inside the archive (`subfile` protocol), so
nothing is unpacked. Compressed zip members are extracted to a temporary file one at a time.

## Stage 1: inventory and quality (`stage1.py`)

For every clip, in parallel and resumable: length, frame rate and resolution (ffprobe); a fast bitstream check,
and if it fails a count of the frames that actually decode; then the keyframes (one every 4 s) at half
resolution, separately for each view: brightness, colour (infrared night mode is grey), sharpness, frame to frame
motion (something in front of the meter), frozen video, and shift against the previous clip (camera moved or
blocked). Clips are grouped into **sessions**: stretches with no camera move. Each day's brightening and
darkening is compared with computed sunrise and sunset as a check on the camera clock.

## Stage 2: finding the meter (`stage2_auto.py`)

For every session, one clean daytime frame from the middle of the session is matched against reference pictures
of each meter (`meter_models.json`, `refs/`), in each view separately: feature matching first, then edge template
matching over scale and rotation. The result is checked, never assumed: for the dial meter, a dark hub disc must
be found at no fewer than 5 of the 6 predicted dial positions, in the same pattern as the reference; for the counter,
the located window, straightened, must show digit wheel edges like the reference window (edge correlation at
least 0.15; real NCL windows score 0.3 to 0.8, other objects about 0). If that fails,
the previous session's positions and then the counter reference are tried; if nothing passes, the session is
flagged and skipped. The output (`stage2/marks.json`) gives each session's meter type and the positions of the
dials or the counter wheels in each view.

## Stage 3: Shipping dial meter (`stage3_shipping.py`, `window_readings.py`)

The meter has six pointer dials: 10,000,000, 1,000,000, 100,000, 10,000 and 1,000 cu ft per turn, and a 5 cu ft
per turn test dial ("FIVE FEET"). `meters.json` lists them with their direction of rotation.

1. **Per clip** (parallel, cached): the meter area is decoded at 2 frames per second. Small camera drift is
   corrected against the session's reference frame, the dial hubs are located, and the test dial is sampled
   along rays from its hub in 720 directions (a brightness profile around the dial) in both views. The slow
   dials are sampled once per clip.
2. **Pointer angle**: per session and per 4 hour block (day and night lighting differ), a pointer free
   background of the test dial is built from the frames themselves (the pointer moves, the face does not).
   Subtracting it leaves the pointer as the darkest direction. Each angle gets a confidence; the two views are
   combined after removing a fixed angle offset between them.
3. **Segments**: continuous stretches of usable frames (broken where none is usable for more than 2 minutes).
   Angles are unwrapped into turns, allowing only forward motion at physically possible speed; short blocked
   stretches (up to about 12 s) are bridged from the flow on either side; a small reading error that repeats
   with each turn (from the camera angle on the dial) is calibrated out per session; and the result is made
   non decreasing (pool adjacent violators). 1 turn = 5 cu ft, so the resolution is about 0.1 cu ft.
4. **Gaps between segments**: the gas used is taken from the slow dials (1,000 and 10,000 cu ft per turn),
   read at both ends of the gap from several clips, minus whatever the test dial measured. If both ends show
   the burner off and the slow dials barely moved, the test dial's own position decides. Where the slow dials
   are hidden at some ends (fog, glare), the nearest reliable slow dial readings before and after are used
   for the whole group of gaps, shared in proportion to their length. Gas across a gap is never allowed above the
   burner's maximum (11.5 cu ft/min); if the slow dials claim more, they were misread, and the gap is filled at the
   flow rate in the hour around it and marked CHECK.
5. **Chaining and anchoring**: all segments and gaps are chained into one series and fitted to the anchors in the
   settings file. Between two anchors, the difference is put into the gaps between them, the least certain
   first (gaps marked CHECK or assumed, then gaps shared over hidden slow dials, then all), in proportion to
   their length and never above the burner maximum, so the series passes through every anchor. The known readings marked "check" are then
   compared.
6. **Products**: the 1 second series (with quality per second), burner firings (runs of steady test dial motion),
   daily and hourly totals.

## Stage 4: NCL counter meter (`stage4_counter.py`, `counter_reader.py`)

The NCL Roots meter shows the reading on number wheels: five white wheels (whole counts, 1 count = 100 cu ft)
and two blue decimal wheels (10 and 1 cu ft). The wheels turn intermittently: a wheel moves only when the wheel to
its right passes from 9 to 0. The last blue wheel is hidden by glare from a screw, and both blue wheels are
invisible in the infrared night pictures.

1. **Per clip** (parallel, cached): the frames are decoded, camera drift is corrected against the session's
   reference frame, and the row of wheels is straightened (perspective transform from Stage 2's corners) into a
   strip of 7 cells. One strip is kept every 5 s, for each view that shows the counter.
2. **Lining up**: the camera's own drift correction sometimes slips by 10 to 40 pixels for a few minutes. Every
   clip's median strip is matched against the typical strip and moved back if it is off by more than a few
   pixels. Camera views that show the counter in fewer than 90% of the sessions are not used (a view that comes
   and goes splits the footage into pieces that look different).
3. **Wheel positions**: the spacing and first position of the wheels are fitted to the strip's brightness
   profile, using only the five white wheels and the dark gaps between them, from the clearest sessions.
4. **Digit matching**: every white wheel in every picture is compared with stored digit shapes
   (`refs/ncl_counter_digits.npz`: several shape variants per digit, daylight and infrared), allowing a shift of
   up to 2 pixels, by normalised correlation. This gives how likely each digit is, per wheel and picture. Each
   wheel's likelihoods are mixed with a little "no idea" (20%), so a wheel that is confidently wrong for a while
   (glare, blur) cannot overrule the others. The shapes are first adapted to the footage being read: decode,
   relearn the shapes from the decoded digits (k means of the matched pictures, keeping the stored shapes as
   well), decode again, twice.
5. **Whole number decoding**: the three lowest white wheels are decoded together as one number (1,000 states)
   with a Viterbi search over all pictures of the recording, under the meter's rules: the count never goes down,
   rises one count at a time, and after rising stays for at least as many pictures as the maximum flow allows
   (30 cu ft/min: at least 180 s per count). Across a gap in the video it may rise by at most the maximum flow
   times the gap length. Because every picture is read as a whole number under these rules, a misread picture
   only affects the minutes around it and cannot shift the readings after it (unlike counting steps).
   The digits above (the two highest wheels) come from an anchor if there is one, otherwise from the best match
   of the pictures over the whole footage. An anchor near the footage is enforced as a hard constraint.
6. **Decimal wheel**: inside each whole count, the first blue wheel's ten steps are decoded (0 to 9 in order),
   with its digit shapes learned from the footage. It is used only where its pictures clearly show that sequence
   (80% of pictures agree), which in practice means daylight. It refines the timing within a count and never
   changes the whole counts.
7. **1 second series**: the reading passes each count (or 10 cu ft step) at the moment the wheel turns (midway
   between the pictures before and after, so within about 2.5 s) and is a straight line between steps.
8. **Self checks**: how often each wheel's best matching digit agrees with the decoded reading (daylight and
   dark separately); 30 minute stretches where none of the decoded wheels is clear are marked CHECK; a WARNING is
   written if a wheel mostly disagrees, or if the stored shapes (before adapting) disagree with the digits that
   never change.

## Validation (December 2026)

| Test | Result |
|---|---|
| Shipping, April 2026, 3 independent pilot readings | +22, +120 and +0 cu ft |
| NCL, April 2026, pilot reading | +1 cu ft |
| NCL, May 2026, 48 counter pictures read by eye over 6 days | rms error 0.6 counts (60 cu ft), max 2.6 counts; total 63,376 vs 63,400 cu ft |
| NCL, 2 May alone, no known reading at all | every digit right from the pictures alone, within 1 count all day |
| Stress tests (noise, contrast, blur, shift, scale, rotation, one view blanked, 10% clips missing) | all pass: Shipping total within 0.6%, NCL May total within 0.1% |
| Shipping with one of its two anchors left out (37 gaps, 5 days) | known readings within 163 cu ft, total within 0.7% |

Full logs and reports of the run that produced these numbers are kept with the results (see
[HANDOVER.md](HANDOVER.md)).

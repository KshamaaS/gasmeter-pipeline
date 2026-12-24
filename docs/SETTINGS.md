# The settings file

Every recording (a batch of footage processed together) has a small JSON settings file. It holds what the video
cannot tell: readings of the meter that someone wrote down or photographed, and the limits of each meter.

## Example

```json
{
  "recording": "Commane lab gas meters, 22 to 30 April 2026",
  "timezone": "America/New_York",
  "meters": {
    "shipping_dial": {
      "max_flow_cuft_per_min": 11.5,
      "known_readings": [
        {"time": "2026-04-27T16:52:59-04:00", "reading": 8359099.5, "use": "anchor",
         "source": "pilot reading, digits confirmed from all dials in the video"},
        {"time": "2026-04-23T04:57:21-04:00", "reading": 8343781.0, "use": "anchor",
         "source": "pilot video, just before the dawn fog on 23 April"},
        {"time": "2026-04-22T20:02:57-04:00", "reading": 8342632.0, "use": "check", "source": "pilot video"}
      ]
    },
    "ncl_counter": {
      "cuft_per_count": 100.0,
      "max_flow_cuft_per_min": 30.0,
      "known_readings": [
        {"time": "2026-04-30T18:37:00-04:00", "reading": 7138940.0, "use": "anchor",
         "source": "pilot reading 71389.4 x 100 cu ft"}
      ]
    }
  }
}
```

The two files used so far, `settings_april2026.json` and `settings_may2026.json`, are complete examples.

## Fields

| Field | Meaning |
|---|---|
| `recording` | a name, shown in the summaries |
| `timezone` | kept for the record; the code currently uses New York time throughout ([LIMITATIONS.md](LIMITATIONS.md)) |
| `meters.shipping_dial.max_flow_cuft_per_min` | the most the Shipping burner can use per minute (11.5). Used to reject impossible readings and to limit gas across gaps. |
| `meters.ncl_counter.cuft_per_count` | gas per count of the NCL counter's units wheel (100 cu ft) |
| `meters.ncl_counter.max_flow_cuft_per_min` | the most the NCL meter can pass per minute (30). Sets how quickly the count may rise. |
| `known_readings` | readings of the meter at known times (below) |

Meters missing from the file get these defaults. A file only needs the meters you have readings for.

## Known readings

Each known reading has:

| Key | Meaning |
|---|---|
| `time` | when it was read, in ISO format **with the UTC offset** (`-04:00` in summer, `-05:00` in winter for New York) |
| `reading` | the meter reading in cubic feet, as the full number. For the NCL counter that is the number on the counter times 100 (71389.4 on the counter is 7138940.0). For the Shipping meter it is the register reading (8359099.5). |
| `use` | `"anchor"` or `"check"` (below) |
| `source` | where it came from (pilot report, photo, read by eye from the video). Shown in the summaries. |

### Anchor or check

* **`anchor`**: a reading you trust. The readings are tied to it: it supplies the digits that never change during
  the footage, and for the Shipping meter the gas across gaps between two anchors is adjusted so the totals agree.
* **`check`**: an independent reading that is only compared, never used. Each summary lists every check with the
  difference. Checks are how you show the readings are right.

An anchor is used only where there is video at its time: for the Shipping meter it must fall inside a stretch of
readable video (otherwise the summary says "not in any segment, not used"); for the NCL counter it must be within
10 minutes of a counter picture. Readings outside the footage are listed as "outside this footage" and otherwise
ignored, so one settings file can hold readings for several recordings.

### How many, and where

* **At least one anchor per recording.** Without one, the Shipping output is gas used since the start, and the NCL
  counter's digits are read from the pictures alone (which works with the stored digit shapes, but an anchor makes
  it certain).
* **Shipping: one anchor on each side of a long or foggy gap.** Inside the video the test dial is accurate to about
  0.1 cu ft. Across gaps the slow dials are used, which are good to 10 to 20 cu ft when visible but can be off by
  hundreds of cu ft when fog or glare hides them for an hour. Gaps like that are marked CHECK in the summary; a
  known reading on each side removes the error.
* **A few checks**, spread over the recording, ideally on different days and in daylight. They cost nothing and
  are the evidence for any publication.

### Getting known readings

* From the pilot reports or photographs taken on site.
* From the video itself: pause a clip in daylight where the digits are clear and write down the reading and the
  time on the camera's clock. Read every dial or wheel. Note in `source` that it was read from the video; for the
  NCL counter, write the whole number shown (the reading is then within 50 cu ft, half a count).
* The time is the clip start (from the file name) plus the position in the clip, or the WYZE on screen clock.

## Common mistakes

* **Missing UTC offset** in `time`: the time would be read as UTC, four or five hours off.
* **NCL reading not multiplied by 100**: 71389.4 instead of 7138940.0.
* **A wrong anchor** shifts everything. If a check disagrees by a large round amount (1,000 or 10,000 cu ft),
  a digit in an anchor is probably wrong.
* **Invalid JSON**: a missing comma or a trailing comma. The pipeline stops with a JSON error that gives the line
  and column; any JSON validator will also point to it.

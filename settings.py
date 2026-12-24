"""
Settings for one recording (one batch of footage), shared by every stage.

A settings file is JSON, for example settings_april2026.json:

{
  "recording": "Commane lab gas meters, April 2026",
  "timezone": "America/New_York",
  "meters": {
    "shipping_dial": {
      "max_flow_cuft_per_min": 11.5,
      "known_readings": [
        {"time": "2026-04-27T16:52:59-04:00", "reading": 8359099.5, "use": "anchor", "source": "..."},
        {"time": "2026-04-22T20:02:57-04:00", "reading": 8342632.0, "use": "check",  "source": "..."}
      ]
    },
    "ncl_counter": { ... }
  }
}

known_readings
  use "anchor": a trusted reading; the 1 second series is fitted to pass through it. With two or more
                anchors, the gaps between them are adjusted so the totals agree.
  use "check":  an independent reading, only compared against (reported in the summary).
  Readings outside the footage are ignored. With no anchor inside the footage, the output is
  "gas used since the start" instead of the meter's own reading.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

METER_DEFAULTS = {
    "shipping_dial": {"max_flow_cuft_per_min": 11.5, "known_readings": []},
    "ncl_counter": {"max_flow_cuft_per_min": 30.0, "cuft_per_count": 100.0, "known_readings": []},
}


def load(path=None):
    """Settings as a dict; meters missing from the file get the defaults."""
    p = Path(path).expanduser() if path else None
    if p is not None and not p.exists():
        raise SystemExit(f"Settings file not found: {p}")
    data = json.loads(p.read_text()) if p else {}
    data.setdefault("recording", p.stem if p else "unnamed recording")
    data.setdefault("timezone", "America/New_York")
    meters = data.setdefault("meters", {})
    for name, defaults in METER_DEFAULTS.items():
        m = meters.setdefault(name, {})
        for k, v in defaults.items():
            m.setdefault(k, v)
    data["_file"] = str(p) if p else "(none given: no known readings, default meter limits)"
    return data


def readings(settings, meter, use):
    """[(time, reading, source)] for one meter, use = "anchor" or "check", in file order."""
    return [(r["time"], float(r["reading"]), r.get("source", ""))
            for r in settings["meters"][meter]["known_readings"] if r.get("use", "check") == use]

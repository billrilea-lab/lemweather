# LemWeather

**Turn a disputed storm date into a sourced weather case file.**

Give LemWeather a property address and a date window. It goes to the
free public record — the same archives a carrier's expert will pull —
and builds the case for (or against) that date:

- **Warnings** — every NWS warning polygon tested against the
  property's exact location: did a Severe Thunderstorm Warning
  actually cover *this house*, and when?
- **Measured wind** — airport/ASOS readings in a ring around the
  property, hourly reports **plus the SPECIAL reports** where the
  day's real peak gusts live. (An hourly-only pull can read a
  45 mph day as 26 mph. LemWeather pulls both.)
- **Near-station weather** — FAWN (Florida Automated Weather Network)
  mesonet stations, often ~4 miles away where the nearest airport is
  15+, with fault/QC guards on the readings.
- **National corroboration** — SPC storm reports and NCEI Storm
  Events checked against the local list, so a day's severity is
  confirmed (or not) in a second and third archive.
- **CoCoRaHS rain** — volunteer rain-gauge reports near the property
  (rain only; the morning-report convention is stated in the output).
- **Road-weather check** — the nearest FDOT RWIS station is reported
  with its distance; where none is near, the report says so out loud
  instead of pretending coverage.
- **Radar exhibit** — archived NEXRAD frames over the property,
  saved as exhibits the same run they are produced.
- **A graded verdict** — every candidate day in the window is ranked
  with honest tiers (PROVEN / SUPPORTED / UNPROVEN), the direction
  fit against the reported damage side is scored, and if the sources
  point to different dates the report says **CONTESTED** and shows
  both — it never quietly picks a winner.

Built entirely from free public data. No accounts, no API keys, no
paid feeds.

## Requirements

- **Python 3** (developed on 3.11+). The engine is **standard
  library only** — no pip installs. (If `certifi` happens to be
  installed it is used as an extra SSL fallback; it is not required.)
- Internet access to the public archives (IEM, NWS/NOAA, SPC, NCEI,
  FAWN, CoCoRaHS).
- `weather_verdict.py` (included) is the verdict layer.
- Optional companion modules `claim_verify` / `claim_decide` are
  **not** included in this public build. The engine detects their
  absence and degrades gracefully — verification is reported as
  "could not run" rather than faked.

## Quick start

```bash
python3 examples/run_example.py
```

That runs the worked example: a generic Tampa address against the
July 10, 2026 storm window, printing the facts and the verdict
layer's ranking. To run your own address, call the engine directly:

```python
import claim_engine, weather_verdict

q = {
    "address": "YOUR ADDRESS",
    "dol": "2026-07-10",     # date being tested, YYYY-MM-DD
    "lookback": 3,           # days before to scan
    "lookahead": 3,          # days after to scan
    "radius": 25,            # station/report radius in miles
    "peril": "wind",
    "client": "", "claim": "", "carrier": "", "policy": "", "denial": "",
}
facts = claim_engine.build(q)                       # the evidence stack
verdict = weather_verdict.analyze(facts, claimed_dol="2026-07-10",
                                  damage_side="North")
```

Set the `LEMW_UA` environment variable to your own contact string if
you run this at volume — the public archives ask automated users to
identify themselves.

## What a finished case looks like

See `demo/`:

- `what-the-buyer-gets.md` — the pipeline, step by step
- `sample-report-jul10.txt` — a complete report for a real storm
  (identifying details removed)
- `radar_2026-07-10_2230Z_context.png` / `..._housebox.png` — the
  radar exhibits, real archived frames
- `frame_metrics.csv` — the frame-by-frame radar measurements
- `cold-run-bay-to-bay.md` — a cold first run on a test address the
  tool had never seen: 45 facts, 0 errors

## Honest limits — read this before you rely on a report

- **Nothing here is measured at the house.** Every wind figure is an
  *estimate* built from the named stations around the property, and
  the report always prints which station and how far away. A gust
  5 miles away is evidence about the storm, not a reading on the roof.
- **A Special Weather Statement is an advisory, not a warning.**
  A day supported only by a statement is reported as UNPROVEN for
  wind, no matter how strong the statement's wording sounds.
- **Direction matters and is reported, not hidden.** If the storm
  blew from the south and the damage is on the north side, the
  report says so — that weakness belongs in the file, not buried.
- **Radar shows where the storm was, never how hard the wind blew.**
  Radar corroborates presence and timing only.
- **FAWN interval readings are 15-minute averages, not gusts.**
  They are labeled as averages everywhere they appear.
- LemWeather assembles and grades evidence. It does not make the
  coverage decision — a human does, with the weaknesses in view.

## Data sources and attribution

- **NWS / NOAA / SPC / NCEI** — United States federal works, public
  domain. Warnings, storm reports, and Storm Events records.
- **IEM (Iowa Environmental Mesonet, Iowa State University)** —
  archive access for ASOS reports, warnings, storm reports and
  NEXRAD imagery. Data accessed via the IEM; please acknowledge the
  IEM in any redistribution, as this project does.
- **FAWN (Florida Automated Weather Network, University of
  Florida/IFAS)** — mesonet data, cited as FAWN wherever used.
- **CoCoRaHS (Community Collaborative Rain, Hail & Snow Network)** —
  volunteer precipitation reports, used under **CC BY 4.0** with
  attribution to CoCoRaHS and its observers.
- **FDOT RWIS** — Florida road-weather station locations, used for
  the nearest-station distance check.

## License

MIT — see `LICENSE`. Free to use, copy, modify, and sell, with the
copyright notice kept. Published by [LemDev](https://lemdev.com).
Done-for-you date-of-loss reports and support are available from
the publisher for firms that would rather not run it themselves. —
contact **desk@lemdev.com**.

## Status

This is the public package of the engine that runs in production
for its author's own claim work (deployed and regression-proven
2026-12-18: old-vs-new field comparison 0 differences, verdict
checks 5/5, cold run on a fresh address 45 facts / 0 errors).

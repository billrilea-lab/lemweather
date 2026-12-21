# LemWeather — Demonstration Case (buyer copy)

**The case:** a Riverview, FL homeowner's wind claim. The insured noticed roof damage in late August 2026; no storm date was on paper. LemWeather tested every candidate date against the public record and the claim was presented with a date of loss of **July 10, 2026**. Client name, street address, coordinates, claim and policy numbers are withheld in this copy. The full named case file stays inside the firm.

**Status words used below:** LIVE = running on the firm's engine of record today · BENCH-PROVEN, NOT DEPLOYED = built and proven with real output, waiting on one install · NOT BUILT = does not exist yet.

## What the buyer receives, step by step

1. **The question goes in** — property address, claimed date, and a window around it (every candidate date is tested, not just the leading one). **LIVE**
2. **Warnings first** — every NWS storm-based warning whose drawn area covers the property. On this case: **two Severe Thunderstorm Warnings covered the house on Jul 10, 2026 (6:15–6:45 PM and 6:45–7:15 PM, tagged 60 mph gusts)** — the only warning-covered day of the whole policy period. **LIVE**
3. **Statements too** — NWS Special Weather Statements, polygon-tested, labeled advisory-only (a statement alone never proves a date). **LIVE**
4. **The station ring** — every reporting station around the property, hourly **plus SPECIAL** reports (the specials carry the peaks), each with distance, peak, and time. This case: Tampa Executive **72.5 mph S at 7:15 PM** (16.5 mi), Tampa Intl 57.5, Albert Whitted 54.1, MacDill 48.3, Plant City 46.0 — one evening, one direction sector, five stations agreeing. **LIVE**
5. **The near station** — FAWN Balm, 4.1 miles away (the airports sit 13–20 miles out): a verified storm ramp peaking 6:30 PM with **2.10 inches of rain** for the day. Interval averages are labeled averages, never dressed up as gusts. **LIVE**
6. **Storm reports** — NWS Local Storm Reports near the property, distance always printed. **LIVE**
7. **The final record** — NCEI Storm Events verification once NOAA publishes (it lags ~2–3 months and the report says so until it lands). For Jul 10 it has landed: two Hillsborough County thunderstorm-wind events. **LIVE**
8. **National corroboration** — the SPC archive checked as a second, independent report layer; it never double-counts the local list. This case: 3 reports within 30 mi on Jul 10 (72 / 58 / 58 mph); zero on Aug 6. **LIVE** (deployed and proven on the firm's engine 2026-12-18)
9. **Neighborhood rain** — CoCoRaHS citizen gauges: 247 gauges within 25 mi of this property; the morning after the storm, the nearest gauge (3.6 mi) reported **1.52 in**. Rain only, morning-report convention stated. **LIVE** (deployed and proven on the firm's engine 2026-12-18)

   > Rain data: CoCoRaHS — Community Collaborative Rain, Hail & Snow Network, used under CC BY 4.0, attributed to CoCoRaHS and its volunteer observers.
10. **Road-weather check** — the output names the nearest FDOT station or says none is near, never silence. This property: nearest 86.0 mi — none near, said out loud. **LIVE** (deployed and proven on the firm's engine 2026-12-18)
11. **The God's-eye exhibit** — real archived NEXRAD frames at the minutes the cell crossed the address: `radar_2026-07-10_2230Z_context.png` (6:30 PM ET, the storm complex over Tampa Bay, house at center), `radar_2026-07-10_2230Z_housebox.png`, and `frame_metrics.csv` (coverage 100%, heavy-core 77.8% at the peak half-hour). Radar corroborates presence and timing; it is never sold as a wind measurement. **PRODUCED WITH EVERY FINISHED REPORT** (exhibit process proven on this case 2026-12-12; not yet an automatic engine output)
12. **The verdict** — every candidate date scored on the whole stack: warning coverage, best measured gust and its distance, direction fit against the damaged side, the insured's own account. If the sources point at different dates the report says **CONTESTED** and shows the table — the professional picks, the tool never buries a disagreement. This case's verdicts: Jul 10 **PROVEN** · Aug 6 SUPPORTED · Sep 2 UNPROVEN. **LIVE**
13. **The written report** — `sample-report-jul10.txt` in this folder is a real delivered report (identifiers stripped): the evening in order, the ring on one page, the three agreeing archives, the radar numbers, the human record — and an **Honest Limits** section that states the claim's weakness (south wind vs north-side damage) before the other side can. **LIVE**
14. **Wind modeled at the exact address (ERA5)** — **NOT BUILT.** The free route is non-commercial-only and stays out of any sold product; the lawful route (Copernicus CDS, CC BY 4.0) waits on the firm's own account step.

## What makes this sellable, in one paragraph
Every number in the report names its source; every estimate is labeled an estimate; the losing dates stay in the file because the carrier will run the same data. It is built entirely on free public data (federal public domain; CoCoRaHS CC BY 4.0 with attribution). What the buyer is paying for is not data — it is the triangulation, the verdict discipline, and a claim-file-ready report that shows its work and states its own weaknesses.

## Data sources and attribution

> **Data sources.** Weather data: National Weather Service / NOAA, the Storm Prediction Center, and the National Centers for Environmental Information — U.S. federal works, public domain. Archive access via the Iowa Environmental Mesonet (IEM), Iowa State University, acknowledged here as the IEM requests. Radar imagery: NEXRAD via the IEM archive. Mesonet data: Florida Automated Weather Network (FAWN), University of Florida/IFAS. Rain data: CoCoRaHS — Community Collaborative Rain, Hail & Snow Network, used under CC BY 4.0, attributed to CoCoRaHS and its volunteer observers. Road-weather station locations: Florida Department of Transportation RWIS, via the IEM. Address geocoding: U.S. Census Bureau. LemWeather's verdicts, rankings, and radar measurements are its own analysis of these sources; wind figures are estimates from the named stations, never measurements at the property.

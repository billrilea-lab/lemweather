"""LemWeather verdict + contested layer (S4 of the Weather-for-PA-Reports plan).

Deterministic rules over an engine facts dict (claim_engine.build output).
No model, no network. Produces, for one claim run:
  - per-candidate-date evidence assembly + verdict
    (PROVEN / SUPPORTED / WEAK / UNPROVEN, per the plan's definitions),
  - wind direction read against the damage side,
  - the CONTESTED call for the claimed date of loss,
  - sensor-fault exclusions (the QC guard's labels when the facts carry
    them; a documented fallback heuristic for pre-guard fact sets),
  - the insured's-account scoring lines,
  - HTML fragments the render path injects into claim_report.build_html.

Doctrine (unchanged): NWS warning polygon over the property > measured wind
near the property (distance always stated) > mesonet interval readings
(labeled, never gusts) > SPS advisory only (statement-only = UNPROVEN) >
NCEI when published > radar > the insured's account, carried alongside.
The pick on a contested date stays with the adjuster; this layer renders
the table and stops there.
"""
import datetime as dt
import html
import re

VERDICT_ORDER = {"PROVEN": 0, "SUPPORTED": 1, "WEAK": 2, "UNPROVEN": 3}
STRONG_WARN_CODES = {"SV", "TO", "EW", "HU", "HI", "TR", "TI", "HW", "SQ", "DS"}
SECTORS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
SECTOR_DEG = {s: i * 22.5 for i, s in enumerate(SECTORS)}


def e(s):
    return html.escape("" if s is None else str(s))


def day_label(d):
    return dt.date.fromisoformat(d).strftime("%b %d, %Y").replace(" 0", " ")


_DIR_WORDS = {"NORTH": "N", "EAST": "E", "SOUTH": "S", "WEST": "W",
              "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW"}


def _dir_deg(d):
    if not d:
        return None
    d = str(d).strip().upper().replace(" ", "").replace("-", "")
    d = _DIR_WORDS.get(d, d)
    return SECTOR_DEG.get(d)


def direction_read(storm_from, damage_side):
    """storm_from / damage_side are compass points the wind came FROM /
    the side of the building damaged. Returns (word, sentence-fragment)."""
    if not damage_side:
        return ("not recorded", "the damage side is not recorded, so no direction read is made")
    a, b = _dir_deg(storm_from), _dir_deg(damage_side)
    if a is None or b is None:
        return ("not recorded", "the storm wind direction is not recorded for this date")
    diff = abs((a - b + 180) % 360 - 180)  # 0 = same direction, 180 = opposite
    if diff <= 45:
        return ("fits", f"wind from the {storm_from} — fits damage on the {damage_side.lower()}-facing side")
    if diff >= 135:
        return ("against", f"wind from the {storm_from} — against damage on the {damage_side.lower()}-facing side")
    return ("sideways", f"wind from the {storm_from} — sideways to damage on the {damage_side.lower()}-facing side")


def parse_dates_in_text(text, dol):
    """'July 10, 2026' / '7/10/26' style dates in adjuster/insured text.
    Mirrors claim_engine.position_days without importing the engine."""
    if not text:
        return []
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    out, year = [], int(dol[:4]) if dol else dt.date.today().year
    for m in re.finditer(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", text):
        mo = m.group(1)[:3].lower()
        if mo in months:
            try:
                out.append(dt.date(int(m.group(3) or year), months.index(mo) + 1, int(m.group(2))).isoformat())
            except ValueError:
                pass
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text):
        y = int(m.group(3) or year)
        y = y + 2000 if y < 100 else y
        try:
            out.append(dt.date(y, int(m.group(1)), int(m.group(2))).isoformat())
        except ValueError:
            pass
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- fault scan
def fault_scan(facts):
    """Return {station_id: {day: {raw, raw_time, counted, source}}} for FAWN
    readings set aside as suspected sensor faults. Engine (post-guard) facts
    carry peak_fault on the station day dicts — those labels win. For
    pre-guard fact sets, a narrow fallback: a FAWN interval peak >= 55 mph
    that is >= 2.2x the day's highest airport gust, with no property warning
    that day, is the verified needle shape (Balm Aug 13/14 2026)."""
    out = {}
    warned_days = {f["day"] for f in facts.get("facts", [])
                   if f["kind"] == "warning" and (f.get("ref") or {}).get("coverage") == "polygon"}
    for s in facts.get("stations", []):
        sid = s.get("id") or ""
        is_fawn = sid.startswith("FAWN-") or "FAWN" in (s.get("name") or "")
        for d in s.get("days", []):
            if d.get("peak_fault"):
                out.setdefault(sid, {})[d["day"]] = {
                    "raw": d.get("peak_raw"), "raw_time": d.get("peak_raw_time"),
                    "counted": d.get("peak"), "source": "engine QC guard"}
            elif is_fawn and d.get("peak") and d["peak"] >= 55 and d["day"] not in warned_days:
                asos_max = 0
                for s2 in facts.get("stations", []):
                    if (s2.get("id") or "").startswith("FAWN-"):
                        continue
                    for d2 in s2.get("days", []):
                        if d2["day"] == d["day"] and (d2.get("peak") or 0) > asos_max:
                            asos_max = d2["peak"]
                if asos_max and d["peak"] >= 2.2 * asos_max:
                    out.setdefault(sid, {})[d["day"]] = {
                        "raw": d["peak"], "raw_time": d.get("peak_time"),
                        "counted": None, "source": "render-layer fallback (pre-guard facts)"}
    return out


# ---------------------------------------------------------------- per-day evidence
def assemble(facts, faults=None):
    """day -> evidence dict, from one (or a merged) engine facts object."""
    if faults is None:
        faults = fault_scan(facts)
    days = {}

    def D(day):
        return days.setdefault(day, {
            "day": day, "prop_warnings": [], "zone_warnings": [], "statements": [],
            "reports": [], "asos": {}, "fawn": {}, "fact_ids": [],
            "engine_score": None, "engine_strength": None})

    by_id = {f["id"]: f for f in facts.get("facts", [])}
    for f in facts.get("facts", []):
        d = D(f["day"])
        d["fact_ids"].append(f["id"])
        ref = f.get("ref") or {}
        if f["kind"] == "warning":
            if ref.get("coverage") == "polygon" and ref.get("code") != "MA":
                d["prop_warnings"].append({"name": ref.get("name") or ref.get("code"),
                                            "code": ref.get("code"), "wind_mph": ref.get("wind_mph"),
                                            "weight": f.get("weight") or 0})
            else:
                d["zone_warnings"].append({"name": ref.get("name") or ref.get("code"), "code": ref.get("code")})
        elif f["kind"] == "statement":
            d["statements"].append({"name": ref.get("name") or "Special Weather Statement",
                                    "wind_mph": ref.get("wind_mph")})
        elif f["kind"] == "report" and ref.get("kind") == "wind" and ref.get("mag"):
            d["reports"].append({"mag": ref["mag"], "miles": ref.get("miles"),
                                  "city": ref.get("city") or "", "source": ref.get("source") or ""})
    for s in facts.get("stations", []):
        sid = s.get("id") or ""
        is_fawn = sid.startswith("FAWN-") or "FAWN" in (s.get("name") or "")
        for sd in s.get("days", []):
            d = D(sd["day"])
            rec = {"peak": sd.get("peak"), "kind": sd.get("peak_kind"), "dir": sd.get("dir"),
                   "time": sd.get("peak_time"), "miles": s.get("miles"), "rain": sd.get("rain"),
                   "thunder": sd.get("thunder")}
            if is_fawn:
                flt = (faults.get(sid) or {}).get(sd["day"])
                rec["fault"] = flt
                if flt and flt.get("counted") is None:
                    rec["peak"] = None  # pre-guard fallback: needle never counts
                d["fawn"][sid] = rec
            else:
                d["asos"][sid] = rec
    for r in facts.get("ranked", []):
        d = D(r["day"])
        d["engine_score"] = r.get("score")
        d["engine_strength"] = r.get("strength")
    return days


def judge_day(d):
    """Deterministic verdict for one assembled day. Returns dict with
    verdict, best_gust {mag, miles, where, dir}, locations_ge40, fawn_best,
    dominant_dir."""
    measured = []  # (mag, miles, location_key, dir, label)
    for sid, rec in d["asos"].items():
        if rec.get("peak"):
            measured.append((rec["peak"], rec.get("miles"), sid, rec.get("dir"),
                             f"{sid} ({rec.get('miles')} mi)"))
    for rep in d["reports"]:
        key = "rep:" + (rep.get("city") or "?")
        # a storm report that matches a station reading (same distance band,
        # near-same number) is the same location, not a second source
        for (mag, mi, k, dr, lab) in measured:
            if k.startswith("FAWN"):
                continue
            if mi is not None and rep.get("miles") is not None and abs(mi - rep["miles"]) <= 2.0 and abs(mag - rep["mag"]) <= 3:
                key = k
                break
        measured.append((rep["mag"], rep.get("miles"), key, None,
                         f"storm report near {rep.get('city')} ({rep.get('miles')} mi)"))
    measured.sort(key=lambda x: -x[0])
    best = None
    if measured:
        m = measured[0]
        best = {"mag": m[0], "miles": m[1], "where": m[4], "dir": m[3]}
    locs40 = {k for (mag, mi, k, dr, lab) in measured if mag >= 40}
    others30 = sum(1 for (mag, mi, k, dr, lab) in measured if 30 <= mag and (not best or lab != best["where"]))
    fawn_best = None
    for sid, rec in d["fawn"].items():
        if rec.get("peak") and (fawn_best is None or rec["peak"] > fawn_best["peak"]):
            fawn_best = {"peak": rec["peak"], "miles": rec.get("miles"), "sid": sid, "dir": rec.get("dir")}
    strong_warn = [w for w in d["prop_warnings"] if w["code"] in STRONG_WARN_CODES or (w.get("weight") or 0) >= 6]
    any_warn = d["prop_warnings"]
    near58 = [m for m in measured if m[0] >= 58 and (m[1] is None or m[1] <= 12)]
    if strong_warn or near58:
        verdict = "PROVEN"
    elif len(locs40) >= 2 or (best and best["mag"] >= 45 and others30 >= 2):
        verdict = "SUPPORTED"
    elif (best and best["mag"] >= 30) or (fawn_best and fawn_best["peak"] >= 20
                                          and (fawn_best.get("miles") or 99) <= 6
                                          and any(r.get("thunder") for r in d["asos"].values())):
        verdict = "WEAK"
    else:
        verdict = "UNPROVEN"
    dom_dir = best.get("dir") if best else None
    if dom_dir is None:
        # strongest airport station's direction (storm reports carry none)
        st = sorted(((rec["peak"], rec.get("dir")) for rec in d["asos"].values() if rec.get("peak")),
                    key=lambda x: -x[0])
        if st and st[0][1]:
            dom_dir = st[0][1]
    if dom_dir is None and measured:
        dirs = [m[3] for m in measured if m[0] >= 30 and m[3]]
        dom_dir = max(set(dirs), key=dirs.count) if dirs else None
    if dom_dir is None and fawn_best:
        dom_dir = fawn_best.get("dir")
    return {"verdict": verdict, "best_gust": best, "locations_ge40": len(locs40),
            "fawn_best": fawn_best, "dominant_dir": dom_dir,
            "strong_warn": strong_warn, "any_warn": any_warn}


def analyze(fact_sets, claimed_dol, damage_side=None, insured_account=""):
    """fact_sets: one engine facts dict, or a list of them (merged windows).
    Returns the full verdict-layer result used by the render path."""
    if isinstance(fact_sets, dict):
        fact_sets = [fact_sets]
    merged = {"facts": [], "stations": [], "ranked": [], "warnings": [], "reports": []}
    seen_stations = {}
    for i, fs in enumerate(fact_sets):
        pre = "" if len(fact_sets) == 1 else "M%d-" % (i + 1)
        for f in fs.get("facts", []):
            f2 = dict(f)
            f2["id"] = pre + f["id"]
            merged["facts"].append(f2)
        for s in fs.get("stations", []):
            sid = s.get("id")
            if sid in seen_stations:
                have = {d["day"] for d in seen_stations[sid]["days"]}
                seen_stations[sid]["days"] += [d for d in s.get("days", []) if d["day"] not in have]
            else:
                s2 = dict(s)
                s2["days"] = list(s.get("days", []))
                seen_stations[sid] = s2
                merged["stations"].append(s2)
        merged["ranked"] += fs.get("ranked", [])
        merged["warnings"] += fs.get("warnings", [])
        merged["reports"] += fs.get("reports", [])
    faults = fault_scan(merged)
    days = assemble(merged, faults)
    if claimed_dol:
        days.setdefault(claimed_dol, {"day": claimed_dol, "prop_warnings": [], "zone_warnings": [],
                                      "statements": [], "reports": [], "asos": {}, "fawn": {},
                                      "fact_ids": [], "engine_score": None, "engine_strength": None})
    cands = []
    for day, d in days.items():
        has_evidence = (d["prop_warnings"] or d["statements"] or d["reports"] or d["fact_ids"]
                        or any((r.get("peak") or 0) >= 25 for r in d["asos"].values())
                        or any((r.get("peak") or 0) >= 17 for r in d["fawn"].values())
                        or day == claimed_dol)
        if not has_evidence:
            continue
        j = judge_day(d)
        word, frag = direction_read(j["dominant_dir"], damage_side)
        cands.append({"day": day, "label": day_label(day), **j,
                      "direction_word": word, "direction_text": frag,
                      "warnings_n": len(d["prop_warnings"]), "statements": d["statements"],
                      "engine_score": d.get("engine_score"),
                      "is_dol": day == claimed_dol,
                      "days_from_dol": (dt.date.fromisoformat(day) - dt.date.fromisoformat(claimed_dol)).days if claimed_dol else 0})
    cands.sort(key=lambda c: (VERDICT_ORDER[c["verdict"]], -(c["best_gust"]["mag"] if c["best_gust"] else 0),
                              -(c["engine_score"] or 0)))
    dol_c = next((c for c in cands if c["is_dol"]), None)
    top = cands[0] if cands else None
    contested, reasons = False, []
    if top and dol_c:
        if top["day"] != claimed_dol:
            contested = True
            reasons.append(f"the strongest weather evidence in the window is on {top['label']} "
                           f"({top['verdict']}), not on the claimed date of loss")
        elif dol_c["verdict"] in ("WEAK", "UNPROVEN"):
            contested = True
            reasons.append(f"the claimed date of loss itself carries only {dol_c['verdict']} wind evidence")
        peers = [c for c in cands if c is not top and c["verdict"] == top["verdict"]
                 and c["best_gust"] and top["best_gust"] and abs(c["best_gust"]["mag"] - top["best_gust"]["mag"]) <= 10]
        if peers and top["day"] == claimed_dol:
            contested = True
            reasons.append(f"{peers[0]['label']} carries the same verdict tier within 10 mph")
    elif top and not dol_c:
        contested = True
        reasons.append("the claimed date of loss has no weather evidence in the window")
    # insured's account scoring
    acct_lines = []
    for dstr in parse_dates_in_text(insured_account or "", claimed_dol or ""):
        c = next((x for x in cands if x["day"] == dstr), None)
        if c:
            bg = c["best_gust"]
            acct_lines.append(f"The insured's account names {c['label']} — that date's verdict is {c['verdict']}"
                              + (f", best measured wind {bg['mag']:g} mph at {bg['where']}" if bg else ", with no measured damaging wind")
                              + ".")
        else:
            acct_lines.append(f"The insured's account names {day_label(dstr)} — no candidate evidence was found for that date in the window.")
    fault_rows = []
    stn_name = {s["id"]: s.get("name") for s in merged["stations"]}
    stn_miles = {s["id"]: s.get("miles") for s in merged["stations"]}
    for sid, per in faults.items():
        for day, flt in per.items():
            fault_rows.append({"day": day, "label": day_label(day), "station": sid,
                               "name": stn_name.get(sid), "miles": stn_miles.get(sid),
                               "raw": flt.get("raw"), "raw_time": flt.get("raw_time"),
                               "source": flt.get("source")})
    fault_rows.sort(key=lambda r: r["day"])
    return {"candidates": cands, "dol": dol_c, "top": top, "contested": contested,
            "contested_reasons": reasons, "faults": fault_rows,
            "insured_lines": acct_lines, "damage_side": damage_side,
            "claimed_dol": claimed_dol}


# ---------------------------------------------------------------- HTML fragments
def summary_html(res, facts_query=None):
    dol = res["dol"]
    top = res["top"]
    out = ["<h2>Date-of-loss verdict</h2>"]
    if res["contested"]:
        out.append("<p style='border:2px solid #b3261e;padding:10px 14px;background:#fdf1f0'>"
                   "<b>DATE OF LOSS: CONTESTED — adjuster pick required.</b> "
                   + e(" ".join(r[0].upper() + r[1:] for r in res["contested_reasons"])) + ".</p>")
    if dol:
        bg = dol["best_gust"]
        s = f"On the claimed date of loss ({dol['label']}), the weather evidence verdict is <b>{dol['verdict']}</b>"
        if dol["warnings_n"]:
            s += f": {dol['warnings_n']} NWS warning(s) covered the property"
        if bg:
            s += f"; the best measured wind was {bg['mag']:g} mph at {e(bg['where'])}"
        if dol["fawn_best"]:
            s += f"; the nearest FAWN mesonet station ({dol['fawn_best']['sid']}, {dol['fawn_best']['miles']} mi) recorded a peak 15-minute interval wind of {dol['fawn_best']['peak']:g} mph (an interval reading, not a gust)"
        s += f". Wind direction read: {e(dol['direction_text'])}."
        out.append("<p>" + s + "</p>")
    if top and (not dol or top["day"] != dol["day"]):
        bg = top["best_gust"]
        s = f"Strongest candidate in the window: {top['label']} — {top['verdict']}"
        if bg:
            s += f", best measured wind {bg['mag']:g} mph at {bg['where']}"
        s += f". Wind direction read: {top['direction_text']}."
        out.append("<p>" + e(s) + "</p>")
    out.append("<p class=note>Verdicts are fixed rules over the facts below: PROVEN = an NWS warning area covered "
               "the property, or wind measured at severe level (58 mph+) within 12 miles. SUPPORTED = measured "
               "wind agreeing at two or more sources at 40 mph+. WEAK = one source, far away, or under those "
               "lines. UNPROVEN = advisory or radar support only, with no damaging wind measured. The verdict "
               "grades the weather evidence for a date; it does not decide the date of loss — on a contested "
               "date, the adjuster picks, and the losing candidates stay in the table.</p>")
    return "\n".join(out)


def candidate_table_html(res):
    rows = []
    shown = res["candidates"][:15]
    for c in shown:
        bg = c["best_gust"]
        fb = c["fawn_best"]
        cover = []
        if c["warnings_n"]:
            cover.append(f"{c['warnings_n']} warning(s) over property")
        if c.get("statements"):
            cover.append("statement covered property")
        rows.append(
            "<tr" + (" class='dol'" if c["is_dol"] else "") + ">"
            f"<td>{e(c['label'])}{' (date of loss)' if c['is_dol'] else ''}</td>"
            f"<td>{'+' if c['days_from_dol'] > 0 else ''}{c['days_from_dol']}</td>"
            f"<td><b>{e(c['verdict'])}</b></td>"
            f"<td>{('%g mph · ' % bg['mag']) + e(bg['where']) if bg else '—'}</td>"
            f"<td>{('%g mph interval · ' % fb['peak']) + e(fb['sid']) + ' (' + str(fb['miles']) + ' mi)' if fb else '—'}</td>"
            f"<td>{e(', '.join(cover)) if cover else '—'}</td>"
            f"<td>{e(c['direction_text'])}</td></tr>")
    extra = len(res["candidates"]) - len(shown)
    tail = (f"<p class=note>{extra} further candidate day(s) with lesser evidence are in the fact list and "
            "station tables below.</p>") if extra > 0 else ""
    return ("<h2>Candidate dates — every date the evidence raises</h2>"
            "<table><thead><tr><th>Date</th><th>Days from loss</th><th>Verdict</th>"
            "<th>Best measured wind (with distance)</th><th>FAWN mesonet peak (interval, not a gust)</th>"
            "<th>Warning / statement coverage</th><th>Wind vs damage side</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>" + tail)


def faults_html(res):
    if not res["faults"]:
        return ""
    rows = "".join(
        f"<li>{e(f['label'])} — {e(f['station'])} ({e(f['name'] or '')}, {e(f['miles'])} mi): a reading of "
        f"{('%g' % f['raw']) if f['raw'] is not None else '?'} mph at {e(f['raw_time'] or '')} was set aside as a "
        f"suspected sensor fault (isolated spike with no supporting ramp and no storm rain) and is not counted "
        f"anywhere in this report. Source of the exclusion: {e(f['source'])}.</li>"
        for f in res["faults"])
    return ("<h2>Readings excluded as sensor faults</h2><ul>" + rows + "</ul>"
            "<p class=note>Excluded readings are named here so nobody — ours or theirs — cites them later by accident.</p>")


def insured_html(res, insured_account):
    if not (insured_account or "").strip():
        return ""
    lines = "".join(f"<p>{e(x)}</p>" for x in res["insured_lines"]) if res["insured_lines"] else \
        "<p class=note>The account names no specific date; it is carried here in the insured's own words and read against the candidate table above.</p>"
    return ("<h2>The insured's account (their words)</h2><blockquote>" + e(insured_account.strip()) + "</blockquote>" + lines)

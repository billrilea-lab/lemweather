"""
LemWeather Desk - claim weather engine (runs only on Bill's PC, never on the public site).

Given an address, a date of loss and a look-back window, it pulls PUBLIC government weather data:
  - NWS storm-based warnings whose drawn warning area covers the property (Iowa Environmental Mesonet archive)
  - NWS Special Weather Statements whose drawn polygon covers the property (IEM SPS polygon service);
    a statement is an advisory, a step below a warning - it asserts conditions, it measures nothing
  - NWS zone warnings for the property's zone (hurricane, tropical storm, high wind...)
  - NWS Local Storm Reports within a radius (wind gusts, hail, tornadoes, flooding, tree/roof damage)
  - Day-by-day peak wind and rain at the nearest NOAA/FAA airport weather stations (ASOS)
  - Day-by-day 15-minute wind and rain at the nearest FAWN mesonet stations (Univ. of Florida/IFAS);
    those are interval readings at 10 m, NOT gusts, and are labeled that way everywhere they appear
It ranks the days, writes plain fact lines (F1, F2...), asks the local model (Ollama) to write the
argument using ONLY those facts, then checks every number in the draft against the facts.

Date-of-loss lookups (2026-11-12): every station day also carries a direction profile of its
strong wind (how much of the day's 15 mph+ wind came from each compass sector), and build()
can add a triage table (facts["dol_scan"]) for the days the evidence raises - each with a
direction fit against the damaged side of the building, a corroboration count (how many
independent sources measured notable wind that day), the rain of the three days before it
(antecedent saturation), and a policy-period flag. scan_dol() anchors the window on the day
the insured first noticed the damage and scans backward to the policy start. The heavy
archive downloads are cached on disk beside the engine so repeat lookups over overlapping
windows reuse them instead of pulling the archives again.

Only the Python standard library is used.
"""
import datetime as dt, time, urllib.error, gzip, io, json, math, os, re, ssl, urllib.parse, urllib.request
try:
    from zoneinfo import ZoneInfo
except Exception:  # very old Python
    ZoneInfo = None

class _USZone(dt.tzinfo):
    """US time zone with daylight saving rules, for Windows Pythons that lack the tz database (no tzdata package)."""
    def __init__(self, std_hours, name):
        self.std, self.name = dt.timedelta(hours=std_hours), name
    def _dst_range(self, year):
        mar = dt.datetime(year, 3, 8); start = mar + dt.timedelta(days=(6 - mar.weekday()) % 7, hours=2)
        nov = dt.datetime(year, 11, 1); end = nov + dt.timedelta(days=(6 - nov.weekday()) % 7, hours=1)
        return start, end
    def dst(self, t):
        if t is None: return dt.timedelta(0)
        s, e = self._dst_range(t.year)
        return dt.timedelta(hours=1) if s <= t.replace(tzinfo=None) < e else dt.timedelta(0)
    def utcoffset(self, t): return self.std + self.dst(t)
    def tzname(self, t): return self.name
    def fromutc(self, t):
        std = (t + self.std).replace(tzinfo=None)
        s, e = self._dst_range(std.year)
        return (t + self.std + (dt.timedelta(hours=1) if s <= std < e else dt.timedelta(0))).replace(tzinfo=self)

_US = {"America/New_York": -5, "America/Detroit": -5, "America/Indiana/Indianapolis": -5, "America/Kentucky/Louisville": -5,
       "America/Chicago": -6, "America/Denver": -7, "America/Phoenix": -7, "America/Los_Angeles": -8}
def get_tz(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return _USZone(_US.get(name, -5), name)

UA = os.environ.get("LEMW_UA", "LemWeather/1.0 (public build; set LEMW_UA to your own contact)")
IEM = "https://mesonet.agron.iastate.edu"
ROOT = os.path.dirname(os.path.abspath(__file__))

# ------------------------------------------------------------------ HTTP (with SSL fallbacks)
_ctxs = None
def _contexts():
    """System certificates first, then certifi (some Windows installs need this), then no check as a last resort."""
    global _ctxs
    if _ctxs is None:
        _ctxs = [ssl.create_default_context()]
        try:
            import certifi
            _ctxs.append(ssl.create_default_context(cafile=certifi.where()))
        except Exception:
            pass
        _ctxs.append(ssl._create_unverified_context())
    return _ctxs

def _is_ssl(e):
    return isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError)

def get(url, timeout=60, headers=None, data=None):
    h = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if headers: h.update(headers)
    last = None
    for i, ctx in enumerate(_contexts()):
        req = urllib.request.Request(url, headers=h, data=data)
        try:
            r = None
            for wait in (0, 4, 10, 20):
                if wait: __import__("time").sleep(wait)
                try:
                    r = urllib.request.urlopen(req, timeout=timeout, context=ctx); break
                except urllib.error.HTTPError as he:
                    if he.code not in (429, 502, 503, 504) or wait == 20: raise
        except Exception as e:
            if _is_ssl(e):
                last = e
                continue
            raise
        if i:
            _contexts().insert(0, _contexts().pop(i))
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw
    raise last

def get_json(url, **k):
    return json.loads(get(url, **k).decode("utf-8", "replace"))

# ------------------------------------------------------------------ archive response cache
# The date-of-loss workflow is iterative ("check July", "now August", "now
# the whole summer"): the same station archives get pulled again and again.
# The heavy archive GETs (IEM ASOS downloads, the FAWN per-year CSVs, the
# warning / storm-report geojson, the SPS zip, the station lists) therefore
# go through an on-disk cache beside the engine, keyed by URL. A response
# whose data window closed more than 14 days ago is a closed archive - the
# archives do not rewrite old months - and is reused however old the copy
# is; anything fresher is reused for 24 hours. Real fetches pause briefly,
# the politeness the old per-station sleeps in build() used to approximate.
# Bypass with LEMWEATHER_NO_CACHE=1 in the environment, or "no_cache": true
# in the query (build/scan_dol set the module flag for their own run).
_CACHE_TTL_H = 24.0
_CACHE_CLOSED_DAYS = 14
NO_CACHE = False

def _cache_path(url):
    import hashlib
    d = os.path.join(ROOT, "cache", "http")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, hashlib.sha256(url.encode()).hexdigest())

def _cached_get(url, timeout=60, closed_before=None):
    """get() through the archive cache. closed_before (a date): when the
    data window ended on or before it AND that date is more than
    _CACHE_CLOSED_DAYS in the past, a cached copy is used at any age."""
    if NO_CACHE or os.environ.get("LEMWEATHER_NO_CACHE"):
        return get(url, timeout=timeout)
    p = _cache_path(url)
    try:
        age_h = (time.time() - os.path.getmtime(p)) / 3600.0
        closed = (closed_before is not None
                  and closed_before <= dt.date.today() - dt.timedelta(days=_CACHE_CLOSED_DAYS))
        if closed or age_h <= _CACHE_TTL_H:
            with open(p, "rb") as f:
                return f.read()
    except OSError:
        pass
    time.sleep(1.2)  # a real fetch: stay polite to the free archives
    raw = get(url, timeout=timeout)
    try:
        with open(p, "wb") as f:
            f.write(raw)
    except OSError:
        pass
    return raw

def _cached_get_json(url, timeout=60, closed_before=None):
    return json.loads(_cached_get(url, timeout=timeout, closed_before=closed_before).decode("utf-8", "replace"))

# ------------------------------------------------------------------ small helpers
def miles(lat1, lon1, lat2, lon2):
    R = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

def compass(deg):
    if deg is None: return ""
    return ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"][int((deg % 360) / 22.5 + 0.5) % 16]

def fnum(x):
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except Exception:
        return None

def point_in_ring(lon, lat, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside

def point_in_geom(lon, lat, g):
    if not g: return False
    polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"] if g["type"] == "MultiPolygon" else []
    for poly in polys:
        if poly and point_in_ring(lon, lat, poly[0]) and not any(point_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False

def local(ts_utc, tz):
    """'2026-07-10T22:58:00Z' -> aware local datetime"""
    t = dt.datetime.fromisoformat(ts_utc.replace("Z", "+00:00"))
    return t.astimezone(tz)

def fmt_day(d):  # date -> "Jul 10, 2026"
    return d.strftime("%b %d, %Y").replace(" 0", " ")

def fmt_time(t):  # datetime -> "6:58 PM"
    return t.strftime("%I:%M %p").lstrip("0")

PH = {  # NWS warning codes -> plain names
    "SV": "Severe Thunderstorm Warning", "TO": "Tornado Warning", "EW": "Extreme Wind Warning",
    "MA": "Special Marine Warning", "FF": "Flash Flood Warning", "FA": "Flood Advisory",
    "SQ": "Snow Squall Warning", "DS": "Dust Storm Warning", "FL": "Flood Warning",
    "HU": "Hurricane", "TR": "Tropical Storm", "TY": "Typhoon", "HI": "Hurricane Wind", "TI": "Tropical Storm Wind",
    "HW": "High Wind", "WI": "Wind Advisory", "SS": "Storm Surge", "CF": "Coastal Flood", "LS": "Lakeshore Flood",
}
SIG = {"W": "Warning", "A": "Watch", "Y": "Advisory", "S": "Statement"}
ZONE_WANT = {"HU", "TR", "TY", "HI", "TI", "HW", "WI", "SS", "CF", "EW"}

LSR_KIND = [  # (match in typetext, kind)
    ("TORNADO", "tornado"), ("FUNNEL", "tornado"), ("WATERSPOUT", "tornado"),
    ("HAIL", "hail"), ("TSTM WND", "wind"), ("THUNDERSTORM WIND", "wind"), ("NON-TSTM", "wind"),
    ("HIGH WIND", "wind"), ("HIGH SUST", "wind"), ("MARINE TSTM", "wind"), ("DOWNBURST", "wind"),
    ("TROPICAL", "tropical"), ("HURRICANE", "tropical"), ("STORM SURGE", "flood"),
    ("FLASH FLOOD", "flood"), ("FLOOD", "flood"), ("HEAVY RAIN", "rain"), ("LIGHTNING", "lightning"),
]
NICE = {"TSTM WND GST": "thunderstorm wind gust", "TSTM WND DMG": "thunderstorm wind damage",
        "MARINE TSTM WIND": "marine thunderstorm wind gust", "NON-TSTM WND GST": "non-thunderstorm wind gust",
        "NON-TSTM WND DMG": "non-thunderstorm wind damage", "HIGH SUST WINDS": "high sustained wind",
        "FLASH FLOOD": "flash flooding", "HEAVY RAIN": "heavy rain", "FUNNEL CLOUD": "funnel cloud"}
def nice_type(t):
    t = (t or "").strip()
    return NICE.get(t.upper(), t.lower())

def lsr_kind(t):
    t = (t or "").upper()
    for k, v in LSR_KIND:
        if k in t: return v
    return "other"

# ------------------------------------------------------------------ data pulls
def geocode(address):
    q = urllib.parse.urlencode({"address": address, "benchmark": "Public_AR_Current", "format": "json"})
    d = _cached_get_json("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?" + q,
                         timeout=30, closed_before=dt.date(2000, 1, 1))  # an address match does not change
    m = d.get("result", {}).get("addressMatches", [])
    if not m:
        raise ValueError("The U.S. Census address finder did not recognize that address. Check the spelling, street number and ZIP, then try again.")
    m = m[0]
    return {"matched": m["matchedAddress"], "lat": m["coordinates"]["y"], "lon": m["coordinates"]["x"],
            "state": (m.get("addressComponents") or {}).get("state", "")}

def nws_point(lat, lon):
    try:
        p = get_json(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", timeout=30,
                     headers={"Accept": "application/geo+json"})["properties"]
        county = p.get("county", "").rsplit("/", 1)[-1]
        zone = p.get("forecastZone", "").rsplit("/", 1)[-1]
        rl = (p.get("relativeLocation") or {}).get("properties", {})
        return {"wfo": p.get("cwa", ""), "tz": p.get("timeZone") or "America/New_York",
                "county_ugc": county, "zone_ugc": zone, "near_city": rl.get("city", "")}
    except Exception:
        return {"wfo": "", "tz": "America/New_York", "county_ugc": "", "zone_ugc": "", "near_city": ""}

def storm_warnings(lat, lon, wfo, sts, ets):
    """Storm-based (polygon) warnings whose drawn area covers the point."""
    q = {"sts": sts, "ets": ets}
    if wfo: q["wfo"] = wfo
    d = _cached_get_json(f"{IEM}/geojson/sbw.geojson?" + urllib.parse.urlencode(q), timeout=90,
                         closed_before=dt.date.fromisoformat(ets[:10]))
    out, seen = [], set()
    for f in d.get("features", []):
        p = f["properties"]
        key = (p.get("wfo"), p.get("phenomena"), p.get("significance"), p.get("eventid"), p.get("issue"))
        if key in seen: continue
        if point_in_geom(lon, lat, f.get("geometry")):
            seen.add(key)
            out.append({"code": p.get("phenomena"), "sig": p.get("significance"), "eventid": p.get("eventid"),
                        "wfo": p.get("wfo"), "issue": p.get("issue"), "expire": p.get("expire"),
                        "wind_mph": fnum(p.get("windtag")) if p.get("windtag") else None,
                        "hail_in": fnum(p.get("hailtag")) if p.get("hailtag") else None,
                        "tornado": p.get("tornadotag"), "damage": p.get("damagetag"),
                        "coverage": "polygon"})
    return out

def _dbf_rows(data):
    """Minimal dBase reader (stdlib only): list of {field: value-string}."""
    import struct as _st
    nrec = _st.unpack("<I", data[4:8])[0]
    hlen = _st.unpack("<H", data[8:10])[0]
    rlen = _st.unpack("<H", data[10:12])[0]
    fields, off = [], 32
    while data[off] != 0x0D:
        fields.append((data[off:off + 11].split(b"\x00")[0].decode(), data[off + 16]))
        off += 32
    rows = []
    for i in range(nrec):
        rec = data[hlen + i * rlen: hlen + (i + 1) * rlen]
        vals, p = {}, 1
        for name, flen in fields:
            vals[name] = rec[p:p + flen].decode("utf-8", "replace").strip()
            p += flen
        rows.append(vals)
    return rows

def _shp_rings(data):
    """Minimal ESRI shapefile polygon reader (stdlib only): per record, a
    list of rings, each ring a list of (lon, lat) points."""
    import struct as _st
    out, pos = [], 100
    while pos + 8 <= len(data):
        _recno, clen = _st.unpack(">II", data[pos:pos + 8])
        body = data[pos + 8: pos + 8 + clen * 2]
        pos += 8 + clen * 2
        if len(body) < 44 or _st.unpack("<i", body[0:4])[0] != 5:
            out.append([])
            continue
        nparts, npts = _st.unpack("<ii", body[36:44])
        starts = list(_st.unpack(f"<{nparts}i", body[44:44 + 4 * nparts])) + [npts]
        poff = 44 + 4 * nparts
        pts = [_st.unpack("<dd", body[poff + 16 * i: poff + 16 * i + 16]) for i in range(npts)]
        out.append([pts[starts[i]:starts[i + 1]] for i in range(nparts)])
    return out

def storm_statements(lat, lon, wfo, sts, ets):
    """Special Weather Statements (SPS) whose drawn polygon covers the
    point. Statements carry no VTEC line and are NOT in the storm-based
    warning archive; the IEM instead serves every polygon-bearing SPS for
    a time range as ONE shapefile (with the statements' wind/hail tags in
    its table), so a whole claim window costs a single download. (An
    earlier version stepped the AFOS text archive product by product -
    correct, but a busy month took hundreds of page fetches; measured
    2026-11-12 and replaced.) Only polygon-bearing statements exist in
    this source, which matches what counts here: a statement whose drawn
    area covers the property."""
    if not wfo:
        return []
    import zipfile
    raw = _cached_get(f"{IEM}/cgi-bin/request/gis/sps.py?sts={sts}&ets={ets}", timeout=180,
                      closed_before=dt.date.fromisoformat(ets[:10]))
    zf = zipfile.ZipFile(io.BytesIO(raw))
    names = zf.namelist()
    rows = _dbf_rows(zf.read(next(n for n in names if n.endswith(".dbf"))))
    polys = _shp_rings(zf.read(next(n for n in names if n.endswith(".shp"))))
    out = []
    for row, rings in zip(rows, polys):
        if row.get("WFO") != wfo:
            continue
        if not any(point_in_ring(lon, lat, r) for r in rings):
            continue
        def _ts(v):
            d = dt.datetime.strptime(v, "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
            return d.strftime("%Y-%m-%dT%H:%MZ")
        wind = fnum(row.get("MAX_WIND"))
        hail = fnum(row.get("MAX_HAIL"))
        out.append({"code": "SPS", "sig": "S", "eventid": None, "wfo": wfo,
                    "issue": _ts(row["ISSUE"]), "expire": _ts(row["EXPIRE"]),
                    "wind_mph": wind, "hail_in": hail if hail else None,
                    "tornado": None, "damage": None, "coverage": "polygon"})
    out.sort(key=lambda s: s["issue"])
    return out

def zone_warnings(lat, lon, sdate, edate):
    """Zone/county warnings (hurricane, tropical storm, high wind...) for the property's area."""
    try:
        d = get_json(f"{IEM}/json/vtec_events_bypoint.py?" + urllib.parse.urlencode(
            {"lat": lat, "lon": lon, "sdate": sdate, "edate": edate}), timeout=60)
    except Exception:
        return []
    out = []
    for e in d.get("events", []):
        if e.get("phenomena") in ZONE_WANT and e.get("significance") in ("W", "A"):
            out.append({"code": e["phenomena"], "sig": e["significance"], "eventid": e.get("eventid"),
                        "wfo": e.get("wfo"), "issue": e.get("issue"), "expire": e.get("expire"),
                        "wind_mph": None, "hail_in": None, "coverage": "zone " + (e.get("ugc") or "")})
    return out

def storm_reports(lat, lon, wfo, sts, ets, radius):
    q = {"sts": sts, "ets": ets}
    if wfo: q["wfos"] = wfo
    d = _cached_get_json(f"{IEM}/geojson/lsr.geojson?" + urllib.parse.urlencode(q), timeout=90,
                         closed_before=dt.date.fromisoformat(ets[:10]))
    out = []
    for f in d.get("features", []):
        p = f["properties"]
        lo, la = f["geometry"]["coordinates"][:2]
        mi = miles(lat, lon, la, lo)
        if mi <= radius:
            out.append({"time": p.get("valid"), "type": p.get("typetext", ""), "kind": lsr_kind(p.get("typetext")),
                        "mag": fnum(p.get("magnitude")), "unit": p.get("unit") or "",
                        "city": p.get("city", ""), "county": p.get("county", ""), "source": p.get("source", ""),
                        "remark": (p.get("remark") or "").strip(), "miles": round(mi, 1),
                        "lat": la, "lon": lo})
    out.sort(key=lambda r: r["time"])
    return out

SPC = "https://www.spc.noaa.gov/climo/reports"

def spc_reports(lat, lon, d0, d1, radius):
    """NOAA Storm Prediction Center daily storm-report files - the NATIONAL
    archive of the same spotter/sensor reports the local NWS list carries,
    kept as an independent corroboration layer. Corroboration only, by
    design: these rows never enter facts[], weights or scores, because a
    report already counted in the local list must not be counted twice
    (the double-count the 2026-11-12 corroboration de-dup removed).
    Federal data, public domain."""
    out = []
    day = d0
    while day <= d1:
        url = f"{SPC}/{day.strftime('%y%m%d')}_rpts.csv"
        try:
            txt = _cached_get(url, timeout=60, closed_before=day + dt.timedelta(days=2)).decode("utf-8", "replace")
        except Exception:
            txt = ""
        kind = None
        for row in __import__("csv").reader(io.StringIO(txt)):
            if not row: continue
            if row[0] == "Time":
                kind = {"F_Scale": "tornado", "Speed": "wind", "Size": "hail"}.get(row[1] if len(row) > 1 else "")
                continue
            if kind is None or len(row) < 7: continue
            la, lo = fnum(row[5]), fnum(row[6])
            if la is None or lo is None: continue
            mi = miles(lat, lon, la, lo)
            if mi > radius: continue
            t = str(row[0]).zfill(4)
            out.append({"time": f"{day.isoformat()}T{t[:2]}:{t[2:]}:00Z", "kind": kind,
                        "mag": fnum(row[1]), "unit": "mph" if kind == "wind" else "in" if kind == "hail" else "",
                        "city": row[2], "county": row[3], "state": row[4],
                        "remark": ",".join(row[7:]).strip(), "miles": round(mi, 1), "lat": la, "lon": lo})
        day += dt.timedelta(days=1)
    out.sort(key=lambda r: r["time"])
    return out

def nearest_stations(lat, lon, state, n=4, max_mi=35):
    nets = [f"{state}_ASOS"] if state else []
    stations = []
    for net in nets:
        try:
            d = _cached_get_json(f"{IEM}/geojson/network/{net}.geojson", timeout=60)
        except Exception:
            continue
        for f in d.get("features", []):
            p = f["properties"]
            if not p.get("online", True) and p.get("archive_end"): continue
            lo, la = f["geometry"]["coordinates"][:2]
            attrs = p.get("attributes") or {}
            gh = attrs.get("GHCNH_ID") or p.get("ncei91") or ""
            stations.append({"id": p.get("sid"), "name": p.get("sname", ""), "lat": la, "lon": lo,
                             "ghcn": gh if str(gh).startswith("USW") else "",
                             "miles": round(miles(lat, lon, la, lo), 1),
                             "reset": int((p.get("attributes") or {}).get("METAR_RESET_MINUTE") or 53)})
    stations.sort(key=lambda s: s["miles"])
    near = [s for s in stations if s["miles"] <= max_mi][:n]
    return near or stations[:2]

def station_days(st, d0, d1, tzname):
    """Day-by-day peak wind (gust or sustained), its time/direction, rain total and thunder for one station.

    The window is fetched one calendar month at a time so the archive cache
    can serve overlapping re-queries: a July lookup followed by a
    July-to-September lookup reuses July instead of pulling it again. The
    rows of the month chunks are the rows of the single whole-window pull,
    in the same order, so the day dicts come out identical either way.
    Each day also gains a direction profile of its strong wind: strong_obs
    counts the observations with wind of 15 mph or more, sector_counts how
    many of those came from each compass sector. A daily peak alone cannot
    say how long the wind sat on the damaged side of a building; this can."""
    rows = []
    cur = d0
    while cur <= d1:
        mend = dt.date(cur.year, 12, 31) if cur.month == 12 else dt.date(cur.year, cur.month + 1, 1) - dt.timedelta(days=1)
        c1 = min(d1, mend)
        q = [("station", st["id"]), ("data", "gust_mph"), ("data", "sped"), ("data", "p01i"), ("data", "wxcodes"),
             ("data", "drct"), ("year1", cur.year), ("month1", cur.month), ("day1", cur.day),
             ("year2", c1.year), ("month2", c1.month), ("day2", c1.day), ("tz", tzname), ("format", "onlycomma"),
             ("latlon", "no"), ("missing", "empty"), ("trace", "0.0001"), ("report_type", "3"), ("report_type", "4")]
        txt = _cached_get(f"{IEM}/cgi-bin/request/asos.py?" + urllib.parse.urlencode(q),
                          timeout=120, closed_before=c1).decode("utf-8", "replace")
        rows += list(__import__("csv").DictReader(io.StringIO(txt)))
        cur = c1 + dt.timedelta(days=1)
    days, rain_periods = {}, {}
    for r in rows:
        v = r.get("valid", "")
        if len(v) < 16: continue
        day = v[:10]
        dd = days.setdefault(day, {"day": day, "peak": None, "peak_time": "", "peak_kind": "", "dir": "",
                                   "rain": 0.0, "thunder": False, "obs": 0, "strong_obs": 0, "sector_counts": {}})
        dd["obs"] += 1
        g, s = fnum(r.get("gust_mph")), fnum(r.get("sped"))
        w = max([x for x in (g, s) if x is not None], default=None)
        if w is not None and w >= 15:
            dd["strong_obs"] += 1
            sec = compass(fnum(r.get("drct")))
            if sec: dd["sector_counts"][sec] = dd["sector_counts"].get(sec, 0) + 1
        for val, kind in ((g, "gust"), (s, "sustained")):
            if val is not None and (dd["peak"] is None or val > dd["peak"]):
                dd["peak"], dd["peak_time"], dd["peak_kind"] = round(val), v[11:16], kind
                dd["dir"] = compass(fnum(r.get("drct")))
        if "TS" in (r.get("wxcodes") or ""): dd["thunder"] = True
        # rain: METAR p01i accumulates from the reset minute; keep the max within each period
        pr = fnum(r.get("p01i"))
        if pr is not None:
            t = dt.datetime.strptime(v, "%Y-%m-%d %H:%M")
            if t.minute > st["reset"]: t = t + dt.timedelta(hours=1)
            key = (t.strftime("%Y-%m-%d %H"))
            rain_periods[key] = max(rain_periods.get(key, 0.0), pr)
    for key, val in rain_periods.items():
        day = key[:10]
        if day in days: days[day]["rain"] += val
    for dd in days.values():
        dd["rain"] = round(dd["rain"], 2)
    return [days[k] for k in sorted(days)]

# ------------------------------------------------------------------ mesonet stations (FAWN)
FAWN = "https://fawn.ifas.ufl.edu"
FAWN_KIND = "15-min interval wind (not a gust)"

def mesonet_stations(lat, lon, n=3, max_mi=35):
    """Nearest FAWN (Florida Automated Weather Network, University of Florida/IFAS) stations.

    FAWN's own station feed lists every station's id, name and coordinates, so the nearest
    stations are found the same way nearest_stations() finds ASOS stations. Returns the
    same dict shape as nearest_stations(); ghcn is "" on purpose - FAWN stations have no
    NOAA GHCN record, so claim_verify leaves their facts honestly unverified
    ("no official record") instead of pretending a cross-check happened."""
    d = _cached_get_json(f"{FAWN}/controller.php/latestobsjson/", timeout=60)
    out = []
    for s in d.get("stnsWxData", []):
        try:
            la, lo = float(s["lat"]), float(s["lng"])
            sid = str(s["stnID"])
        except Exception:
            continue
        name = (s.get("stnName") or "").strip()
        if not name: continue
        out.append({"id": f"FAWN-{sid}", "name": f"{name} (FAWN mesonet)", "lat": la, "lon": lo,
                    "ghcn": "", "miles": round(miles(lat, lon, la, lo), 1), "reset": 53,
                    "network": "FAWN", "fawn_id": sid, "fawn_folder": f"{name}_{sid}"})
    out.sort(key=lambda s: s["miles"])
    return [s for s in out if s["miles"] <= max_mi][:n]

def mesonet_station_days(st, d0, d1, tzname):
    """Day-by-day FAWN readings for one station, in station_days()' day-dict shape.

    FAWN publishes one CSV per station per year of 15-minute observations
    (data/fawnpub/15_minute_obs/BY_STATION/<Name>_<id>/<year>.csv). Its
    "Wind Speed (mph)" column is the wind for each 15-minute interval at 10 m -
    an INTERVAL reading, never a 5-second gust - so peak_kind carries FAWN_KIND
    and the fact text repeats it; a FAWN peak must never be swapped for an ASOS
    gust. Rain is the sum of the day's 15-minute "Rainfall Amount (in)" values,
    with one measured QC guard (below). FAWN records no thunder, so thunder
    stays False. CSV timestamps are the station's local time as published;
    days are grouped by the printed date.

    Rain QC guard, and why: the raw archive contains gauge faults. Measured
    2026-11-12: Dover's file shows single 15-minute intervals of 1.54, 1.83 and
    2.88 in on the Milton night (2024-10-09/10) and a 46.3 in month, while Balm
    and Strawberry Plant City in the same storm topped out at 0.89-1.02 in per
    interval and 6-9 in for the day - a clogged funnel dumping, not weather.
    So: any single interval over 1.50 in is excluded as a gauge fault, and a
    day still totalling over 15.00 in after that is reported as rain 0.0 (no
    reliable rain total) rather than printing a number nobody can defend.

    Wind QC guard, and why (added 2026-11-12, the rain guard's twin): the
    archive holds WIND sensor faults too - isolated spikes in an otherwise
    calm, dry day. Verified interval-by-interval 2026-11-12 in the raw CSVs:
    Balm 69.62 mph on 2026-08-13 and 68.75 on 2026-08-14, 29.81 on 2026-08-20,
    26.82 on 2026-09-08; Dover 29.24 on 2026-09-08 and 53.40 on 2026-09-10 -
    each a one-or-two-interval needle (nothing else that day reached half of
    it, no interval came near it as a peer, and the day was effectively
    rainless) while real storm days at the same stations (2026-07-10,
    2026-07-17, 2026-08-05, 2026-08-29) show a ramp: at least three intervals
    at half the peak or better. So a day's peak is treated as a SUSPECT
    SENSOR FAULT when the peak is 20 mph or more AND at most 2 intervals
    reach half of it AND the second-highest interval is under 75% of it AND
    the day's rain is under 1.00 in. The day's counted peak then falls back
    to the highest interval under half the raw peak; the raw reading is kept
    on the day dict (peak_raw, peak_raw_time, peak_raw_dir, peak_fault) and
    named in the fact text - shown, labeled, never silently deleted, never
    counted. build() adds one narrow relief on top: if an NWS warning with a
    strong-wind code covered the property that day, the reading is restored
    (a violent event at the property is then independently documented).
    Same-day readings at OTHER stations are deliberately NOT corroboration:
    measured 2026-11-12, an ordinary gusty day at the airports (peaks of
    18-31 mph, a different physical quantity - gusts, not 15-minute
    averages) and even a second station's own faulty needle were enough to
    "corroborate" all three smaller verified faults under a half-value
    test, while the needle's own calm neighboring intervals prove it false
    at its own station regardless of weather anywhere else."""
    days = {}
    series = {}
    for year in range(d0.year, d1.year + 1):
        url = (f"{FAWN}/data/fawnpub/15_minute_obs/BY_STATION/"
               + urllib.parse.quote(st["fawn_folder"]) + f"/{year}.csv")
        # a past year's file is a closed archive; the current year's file is
        # reused for a day (its Dec 31 end date keeps it on the TTL path)
        txt = _cached_get(url, timeout=180, closed_before=dt.date(year, 12, 31)).decode("utf-8", "replace")
        rows = list(__import__("csv").DictReader(io.StringIO(txt)))
        if rows and "Wind Speed (mph)" not in rows[0]:
            raise ValueError(f"FAWN CSV for {st['id']} year {year} has unexpected columns: {list(rows[0])[:6]}")
        for r in rows:
            v = (r.get("Date Time") or "")[:16]
            if len(v) < 16: continue
            day = v[:10]
            if day < d0.isoformat() or day > d1.isoformat(): continue
            dd = days.setdefault(day, {"day": day, "peak": None, "peak_time": "", "peak_kind": "",
                                       "dir": "", "rain": 0.0, "thunder": False, "obs": 0})
            dd["obs"] += 1
            w = fnum(r.get("Wind Speed (mph)"))
            if w is not None:
                series.setdefault(day, []).append((v[11:16], w, compass(fnum(r.get("Wind Direction (deg)")))))
            if w is not None and (dd["peak"] is None or w > dd["peak"]):
                dd["peak"], dd["peak_time"], dd["peak_kind"] = round(w), v[11:16], FAWN_KIND
                dd["dir"] = compass(fnum(r.get("Wind Direction (deg)")))
            pr = fnum(r.get("Rainfall Amount (in)"))
            if pr is not None and pr <= 1.5: dd["rain"] += pr  # >1.5 in / 15 min = gauge fault, excluded (see docstring)
    for dd in days.values():
        if dd["rain"] > 15.0: dd["rain"] = 0.0  # fault signature: no reliable rain total for that day
        dd["rain"] = round(dd["rain"], 2)
        # ---- wind QC guard (see docstring): an isolated needle of a peak in
        # an otherwise calm, dry day is a sensor fault, not weather. The raw
        # reading stays on the day dict and is named in the fact text; it
        # simply never counts as the day's peak.
        dd["peak_fault"] = False
        iv = series.get(dd["day"], [])
        if dd["peak"] is not None and dd["peak"] >= 20 and iv:
            raw = max(x[1] for x in iv)
            half_ct = sum(1 for x in iv if x[1] >= 0.5 * raw)
            srt = sorted((x[1] for x in iv), reverse=True)
            peer = srt[1] if len(srt) > 1 else 0.0
            if half_ct <= 2 and peer < 0.75 * raw and dd["rain"] < 1.0:
                dd["peak_fault"] = True
                dd["peak_raw"], dd["peak_raw_time"], dd["peak_raw_dir"] = dd["peak"], dd["peak_time"], dd["dir"]
                keep = [x for x in iv if x[1] < 0.5 * raw]
                if keep:
                    t2, w2, d2 = max(keep, key=lambda x: x[1])
                    dd["peak"], dd["peak_time"], dd["dir"] = round(w2), t2, d2
                else:
                    dd["peak"], dd["peak_time"], dd["dir"] = None, "", ""
        # ---- direction profile of the day's strong wind (the mesonet twin
        # of the station_days profile): 15-minute intervals at 15 mph or
        # more, counted by the sector the wind came FROM. On a fault day the
        # set-aside needle interval is left out - the day's real wind is the
        # wind the fallback peak came from, not the spike.
        prof = [(w, dr) for (_t, w, dr) in iv if w >= 15]
        if dd["peak_fault"]:
            prof = [(w, dr) for (w, dr) in prof if w < 0.5 * (dd.get("peak_raw") or 0)]
        dd["strong_obs"] = len(prof)
        sc = {}
        for _w, dr in prof:
            if dr: sc[dr] = sc.get(dr, 0) + 1
        dd["sector_counts"] = sc
    return [days[k] for k in sorted(days)]

# ------------------------------------------------------------------ date-of-loss triage helpers
SECTORS16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
_DIR_WORDS16 = {"NORTH": "N", "EAST": "E", "SOUTH": "S", "WEST": "W",
                "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW"}

# ------------------------------------------------------------------ CoCoRaHS rain gauges + FDOT RWIS
COCORAHS_KIND = "daily precipitation (24 h ending the morning of the report date)"

def cocorahs_days(lat, lon, state, d0, d1, radius):
    """CoCoRaHS citizen rain gauges (Community Collaborative Rain, Hail &
    Snow Network) via the Iowa Mesonet daily service. RAIN ONLY - these
    gauges do not measure wind, and their numbers never enter facts[],
    weights or scores. Convention, stated wherever the numbers appear:
    a gauge's daily figure is reported in the morning and covers the
    24 hours ending that morning, so an evening storm's rain lands in
    the NEXT morning's report. Terms read first-hand 2026-12-12:
    CoCoRaHS data are CC BY 4.0, expressly available to the private
    sector, with source acknowledgment asked - given in sources[]."""
    net = _cached_get_json(f"{IEM}/geojson/network/{state}_COCORAHS.geojson", timeout=60)
    gauges = []
    for f in net.get("features", []):
        pr = f["properties"]
        lo, la = f["geometry"]["coordinates"][:2]
        mi = miles(lat, lon, la, lo)
        if mi <= radius:
            gauges.append({"id": pr.get("sid"), "name": pr.get("sname", ""), "miles": round(mi, 1)})
    gauges.sort(key=lambda g: g["miles"])
    days = []
    day = d0
    while day <= d1:
        try:
            d = _cached_get_json(f"{IEM}/api/1/daily.json?network={state}_COCORAHS&date={day.isoformat()}",
                                 timeout=90, closed_before=day + dt.timedelta(days=2))
            rows = d.get("data") or []
        except Exception:
            rows = []
        by_id = {r.get("station"): r.get("precip") for r in rows}
        rep = []
        for g in gauges:
            v = by_id.get(g["id"])
            if v is not None:
                rep.append({**g, "precip": round(float(v), 2)})
        if rep:
            near10 = [r for r in rep if r["miles"] <= 10]
            days.append({"day": day.isoformat(), "gauges_reporting": len(rep),
                         "nearest": rep[:8],
                         "max_within_10mi": max((r["precip"] for r in near10), default=None)})
        day += dt.timedelta(days=1)
    return {"gauges_within_radius": len(gauges), "days": days}

def rwis_check(lat, lon, state):
    """FDOT road-weather stations (RWIS) via the Iowa Mesonet network
    list. Most properties have none nearby; the point of the check is
    that the output SAYS so instead of the layer silently vanishing."""
    try:
        net = _cached_get_json(f"{IEM}/geojson/network/{state}_RWIS.geojson", timeout=60)
    except Exception:
        return None
    best = None
    for f in net.get("features", []):
        lo, la = f["geometry"]["coordinates"][:2]
        mi = miles(lat, lon, la, lo)
        if best is None or mi < best["miles"]:
            best = {"id": f["properties"].get("sid"), "name": f["properties"].get("sname", ""),
                    "miles": round(mi, 1)}
    return best

def _sector16(name):
    """'North', 'north-facing', 'N' -> 'N' (the sector the wind comes FROM
    to strike that side). None when no side was recorded."""
    if not name: return None
    s = str(name).strip().upper().replace(" ", "").replace("-", "").replace("FACING", "")
    s = _DIR_WORDS16.get(s, s)
    return s if s in SECTORS16 else None

def _wedge(center):
    """The three sectors centred on `center`: the directions wind can come
    from and still strike that face of the building head-on or near it."""
    i = SECTORS16.index(center)
    return {SECTORS16[(i + k) % 16] for k in (-1, 0, 1)}

def _day_direction(stations, SD, day, center):
    """Direction fit for one day, from the station days' direction profiles:
    the share of the day's strong wind (15 mph or more) that came FROM the
    wedge facing the damaged side, distance-weighted so the near stations
    speak loudest. 1.0 = every strong reading that day blew onto the
    damaged face; 0.0 = none did. None when the day had too little strong
    wind (under 4 strong observations ring-wide) to read honestly."""
    wedge = _wedge(center)
    raw, tot, inw = 0, 0.0, 0.0
    for i, s in enumerate(stations):
        d = SD[i].get(day)
        if not d: continue
        wgt = 1.0 / max(float(s.get("miles") or 25), 2.0)
        for sec, ct in (d.get("sector_counts") or {}).items():
            raw += ct
            tot += wgt * ct
            if sec in wedge: inw += wgt * ct
    if raw < 4 or not tot: return None
    return round(inw / tot, 2)

def _day_corroboration(stations, SD, reps, day):
    """How many independent sources measured notable wind on `day`, with
    the parts listed: airport stations at a 25 mph+ peak, FAWN stations at
    a counted 17 mph+ interval peak, NWS storm reports of 30 mph+ wind.
    One loud station is not the same evidence as five sources agreeing,
    and a date-of-loss table should say which it is looking at. A storm
    report that matches a station's own reading (same distance band,
    near-same number) is that station reporting itself - the verdict
    layer's rule - and does not count as a second source."""
    parts = []
    for i, s in enumerate(stations):
        d = SD[i].get(day)
        if not d or not d.get("peak"): continue
        if s["id"].startswith("FAWN-"):
            if d["peak"] >= 17:
                parts.append({"source": s["id"], "kind": FAWN_KIND, "peak": d["peak"], "miles": s["miles"]})
        elif d["peak"] >= 25:
            parts.append({"source": s["id"], "kind": d.get("peak_kind") or "gust", "peak": d["peak"], "miles": s["miles"]})
    stn = list(parts)
    for r in reps:
        if r.get("day") == day and r["kind"] == "wind" and (r["mag"] or 0) >= 30:
            if any(abs(p["miles"] - r["miles"]) <= 2.0 and abs(p["peak"] - r["mag"]) <= 3 for p in stn):
                continue  # the station's own report of itself
            parts.append({"source": f"storm report near {r['city']}", "kind": "storm report",
                          "peak": r["mag"], "miles": r["miles"]})
    parts.sort(key=lambda p: p["miles"])
    return {"sources": len(parts), "parts": parts}

# ------------------------------------------------------------------ assemble facts
def build(q, progress=lambda m: None):
    """q: dict with address, dol (YYYY-MM-DD), lookback, lookahead, radius, peril, client, claim, carrier, policy, denial.
    Date-of-loss lookups may add: noticed / reported (YYYY-MM-DD), damage_side ('North'),
    policy_start / policy_end (YYYY-MM-DD), claimed_dol (when the window is anchored on
    another date, e.g. the noticed date in scan_dol), no_cache."""
    global NO_CACHE
    NO_CACHE = bool(q.get("no_cache"))
    dol = dt.date.fromisoformat(q["dol"])
    back, ahead = int(q.get("lookback") or 30), int(q.get("lookahead") or 3)
    radius = float(q.get("radius") or 15)
    peril = (q.get("peril") or "wind").lower()
    d0, d1 = dol - dt.timedelta(days=back), dol + dt.timedelta(days=ahead)
    # date-of-loss inputs (all optional; absent = the pre-2026-11-12 behaviour)
    dmg_center = _sector16(q.get("damage_side"))
    noticed = q.get("noticed") or ""
    reported = q.get("reported") or ""
    pol0 = q.get("policy_start") or ""
    pol1 = q.get("policy_end") or ""
    claimed_day = q.get("claimed_dol") or q["dol"]

    progress("Finding the address")
    place = geocode(q["address"])
    place.update(nws_point(place["lat"], place["lon"]))
    tz = get_tz(place["tz"])
    sts = dt.datetime.combine(d0, dt.time(0), tz).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    ets = dt.datetime.combine(d1 + dt.timedelta(days=1), dt.time(0), tz).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

    errors = []
    progress("Checking NWS warnings over the property")
    try: warns = storm_warnings(place["lat"], place["lon"], place["wfo"], sts, ets)
    except Exception as e: warns = []; errors.append(f"Storm-based warnings could not be loaded ({e}).")
    warns += zone_warnings(place["lat"], place["lon"], d0.isoformat(), d1.isoformat())

    progress("Checking NWS special weather statements over the property")
    try: stmts = storm_statements(place["lat"], place["lon"], place["wfo"], sts, ets)
    except Exception as e: stmts = []; errors.append(f"Special weather statements could not be loaded ({e}).")

    progress("Loading NWS storm reports nearby")
    try: reps = storm_reports(place["lat"], place["lon"], place["wfo"], sts, ets, radius)
    except Exception as e: reps = []; errors.append(f"Storm reports could not be loaded ({e}).")

    progress("Checking the SPC national storm-report archive")
    try: spc = spc_reports(place["lat"], place["lon"], d0, d1, radius)
    except Exception as e: spc = []; errors.append(f"SPC national storm reports could not be loaded ({e}).")
    for r in spc:
        t = local(r["time"], tz)
        r["day"], r["at"] = t.date().isoformat(), fmt_time(t)

    progress("Reading the nearest airport weather stations")
    stations = nearest_stations(place["lat"], place["lon"], place["state"])
    for s in stations:
        try: s["days"] = station_days(s, d0, d1, place["tz"])
        except Exception as e: s["days"] = []; errors.append(f"Station {s['id']} could not be loaded ({e}).")

    progress("Reading the nearest FAWN mesonet stations")
    try: meso = mesonet_stations(place["lat"], place["lon"])
    except Exception as e: meso = []; errors.append(f"FAWN mesonet stations could not be loaded ({e}).")
    for s in meso:
        try: s["days"] = mesonet_station_days(s, d0, d1, place["tz"])
        except Exception as e: s["days"] = []; errors.append(f"FAWN station {s['id']} could not be loaded ({e}).")
    stations += meso

    progress("Reading neighborhood rain gauges (CoCoRaHS)")
    try: coco = cocorahs_days(place["lat"], place["lon"], place["state"], d0, d1, radius)
    except Exception as e: coco = {"gauges_within_radius": 0, "days": []}; errors.append(f"CoCoRaHS rain gauges could not be loaded ({e}).")

    progress("Checking FDOT road-weather stations (RWIS)")
    rwis = rwis_check(place["lat"], place["lon"], place["state"])

    # ---- antecedent rain: what fell in the three days BEFORE each day, at
    # the same station. A modest rain day on ground already saturated by
    # three wet days is a different water-loss candidate than the same day
    # after a dry week; the day's own total alone cannot say which it is.
    # Only days inside this window can be counted - rain_prior72_days says
    # how many of the three prior days the window actually covers.
    for s in stations:
        ds = sorted(s.get("days", []), key=lambda d: d["day"])
        for i, d in enumerate(ds):
            prev = [x for x in ds[max(0, i - 3):i]
                    if (dt.date.fromisoformat(d["day"]) - dt.date.fromisoformat(x["day"])).days <= 3]
            d["rain_prior72"] = round(sum(x["rain"] for x in prev), 2)
            d["rain_prior72_days"] = len(prev)

    # ---- wind QC relief (the mesonet wind guard's second half, deliberately
    # narrow - see the mesonet_station_days docstring): a FAWN peak set aside
    # as a suspected sensor fault is restored only when an NWS warning with a
    # strong-wind code covered the property that day. Other stations' same-day
    # readings do NOT corroborate a 15-minute average (measured: they restored
    # every smaller verified fault), and no warning at all covered the
    # property on any of the verified fault days.
    strong_warn_days = {local(w["issue"], tz).date().isoformat() for w in warns
                        if w["code"] in ("SV", "TO", "EW", "HU", "HI", "TR", "TI", "HW")}
    for s in stations:
        for d in s.get("days", []):
            if d.get("peak_fault") and d["day"] in strong_warn_days:
                d["peak"] = d["peak_raw"]; d["peak_time"] = d["peak_raw_time"]; d["dir"] = d["peak_raw_dir"]
                d["peak_fault"] = False; d["peak_corroborated"] = True

    # ---- normalize to local days
    for w in warns:
        a, b = local(w["issue"], tz), local(w["expire"], tz)
        w["day"], w["from"], w["to"] = a.date().isoformat(), fmt_time(a), fmt_time(b)
        w["name"] = PH.get(w["code"], w["code"]) + ("" if w["code"] in ("SV","TO","EW","MA","FF","FA","SQ","DS","FL") else " " + SIG.get(w["sig"], ""))
    warns.sort(key=lambda w: w["issue"])
    for s in stmts:
        a, b = local(s["issue"], tz), local(s["expire"], tz)
        s["day"], s["from"], s["to"] = a.date().isoformat(), fmt_time(a), fmt_time(b)
        s["name"] = "Special Weather Statement"
    stmts.sort(key=lambda s: s["issue"])
    for r in reps:
        t = local(r["time"], tz)
        r["day"], r["at"] = t.date().isoformat(), fmt_time(t)

    # ---- facts, grouped by day
    facts, fid = [], [0]
    def add(day, text, kind, weight=0.0, ref=None):
        fid[0] += 1
        f = {"id": f"F{fid[0]}", "day": day, "text": text, "kind": kind, "weight": weight}
        if ref is not None: f["ref"] = ref
        facts.append(f)
        return f["id"]

    windy = peril in ("wind", "wind-driven rain", "hail", "tornado", "hurricane")
    by_day = {}
    for w in warns:
        tag = []
        if w.get("wind_mph") and w["code"] == "MA":
            tag.append(f"winds of {w['wind_mph']:.0f} knots ({w['wind_mph'] * 1.15078:.0f} mph) or more over nearby waters")
        elif w.get("wind_mph"): tag.append(f"up to {w['wind_mph']:.0f} mph wind")
        if w.get("hail_in"): tag.append(f"{w['hail_in']:g} in hail")
        where = ("whose warning area covered the property" if w["coverage"] == "polygon" and w["code"] != "MA"
                 else "whose marine warning area reached the property's location" if w["coverage"] == "polygon"
                 else "for the property's NWS zone")
        wt = {"TO": 14, "EW": 14, "SV": 10, "HU": 16, "HI": 14, "TR": 10, "TI": 9, "HW": 7, "WI": 3, "MA": 1.5,
              "FF": 6, "FA": 2, "FL": 3, "SS": 6, "CF": 3}.get(w["code"], 2)
        if not windy and w["code"] in ("FF", "FA", "FL", "SS", "CF"): wt += 6
        if windy and w["code"] in ("FF", "FA", "FL"): wt = 1
        txt = (f"{fmt_day(dt.date.fromisoformat(w['day']))}, {w['from']} to {w['to']}: NWS issued a {w['name']} {where}"
               + (f" ({', '.join(tag)})" if tag else "") + ".")
        by_day.setdefault(w["day"], []).append(add(w["day"], txt, "warning", wt, w))

    # special weather statements: advisory coverage facts (weight small - a
    # statement asserts, it does not measure; the verdict layer reads the
    # kind, and a statement-only day stays UNPROVEN for wind)
    for s in stmts:
        tag = f" (wind gusts up to {s['wind_mph']:.0f} mph)" if s.get("wind_mph") else ""
        txt = (f"{fmt_day(dt.date.fromisoformat(s['day']))}, {s['from']} to {s['to']}: NWS issued a Special Weather Statement "
               f"whose statement area covered the property{tag}. A statement is an advisory, a step below a warning.")
        by_day.setdefault(s["day"], []).append(add(s["day"], txt, "statement", 1.0, s))

    # storm reports: every wind/hail/tornado within radius; others only within 10 mi
    for r in reps:
        if r["kind"] in ("rain", "lightning", "other") and r["miles"] > 10: continue
        mag = ""
        if r["mag"] is not None:
            mag = f" of {r['mag']:g} {'in' if r['unit'].lower().startswith('inch') else r['unit'].lower()}"
        where = f"{r['miles']} mi from the property ({r['city']}, {r['county']} County)"
        rem = (" Note: " + r["remark"][:160]) if r["remark"] else ""
        wt = 0.0
        if r["kind"] == "wind" and r["mag"]: wt = max(0, (r["mag"] - 30) / 4) * (1.0 if r["miles"] <= 10 else 0.6)
        elif r["kind"] == "wind": wt = 2.5 if r["miles"] <= 10 else 1.5  # damage report without a number
        elif r["kind"] == "hail": wt = (4 + 4 * (r["mag"] or 0.5)) * (1.0 if r["miles"] <= 10 else 0.6)
        elif r["kind"] == "tornado": wt = 8 if r["miles"] <= 10 else 4
        elif r["kind"] in ("flood", "tropical"): wt = 3
        txt = (f"{fmt_day(dt.date.fromisoformat(r['day']))}, {r['at']}: NWS storm report: {nice_type(r['type'])}{mag}, "
               f"{where}, source {r['source'] or 'not stated'}.{rem}")
        by_day.setdefault(r["day"], []).append(add(r["day"], txt, "report", wt, r))

    # stations: peak days (>= 30 mph), heavy rain days (>= 1 in), plus the date of loss and the day before
    # (the CLAIMED date of loss - which differs from the window anchor only in scan_dol runs)
    dol_s = dol.isoformat()
    _cd = dt.date.fromisoformat(claimed_day)
    key_days = {claimed_day, (_cd - dt.timedelta(days=1)).isoformat()}
    for s in stations:
        for d in s["days"]:
            notable = (d["peak"] or 0) >= 30 or d["rain"] >= 1.0 or d["day"] in key_days or d.get("peak_fault")
            if not notable: continue
            parts = []
            if d["peak"] is not None:
                parts.append(f"peak wind {d['peak']} mph ({d['peak_kind']}{', from the ' + d['dir'] if d['dir'] else ''}) at {fmt_time(dt.datetime.strptime(d['peak_time'], '%H:%M'))}")
            if d.get("peak_fault"):
                parts.append(f"a {FAWN_KIND} reading of {d['peak_raw']} mph at {fmt_time(dt.datetime.strptime(d['peak_raw_time'], '%H:%M'))} was set aside as a suspected sensor fault (an isolated spike with no supporting ramp and no storm rain) and is not counted")
            parts.append(f"rain {d['rain']:.2f} in")
            if d["thunder"]: parts.append("thunderstorms observed")
            txt = (f"{fmt_day(dt.date.fromisoformat(d['day']))}: station {s['id']} ({s['name']}), {s['miles']} mi away: "
                   + "; ".join(parts) + ".")
            wt = 0.0
            if d["peak"]: wt += max(0, (d["peak"] - 30) / 3) * (1.0 if s["miles"] <= 12 else 0.6)
            if peril in ("wind-driven rain", "water", "flood") and d["rain"] >= 1: wt += d["rain"] * 1.5
            by_day.setdefault(d["day"], []).append(add(d["day"], txt, "station", wt, {"station": s["id"], "miles": s["miles"], **d}))

    # ---- check facts against a second official source (NOAA NCEI daily records, original NWS warning text)
    tmp = {"facts": facts, "place": place, "stations": stations,
           "query": {"from": d0.isoformat(), "to": d1.isoformat()}}
    try:
        import claim_verify
        claim_verify.verify(tmp, get, progress)
        verification = tmp.get("verification", {})
    except Exception as e:
        verification = {"counts": {}, "notes": [f"Verification could not run ({e})."]}
    for f in facts:
        v = f.get("verify") or {}
        if f["kind"] == "station" and v.get("status") == "official_higher":
            o = v["official"]["gust"]
            f["ref"]["peak_hourly"], f["ref"]["peak"], f["ref"]["peak_kind"] = f["ref"]["peak"], round(o), "official 5-second gust"
            sm = next((x["miles"] for x in stations if x["id"] == f["ref"]["station"]), 99)
            f["weight"] = max(0, (o - 30) / 3) * (1.0 if sm <= 12 else 0.6)

    # ---- rank days
    ranked = []
    for day, ids in by_day.items():
        fs = [f for f in facts if f["id"] in ids]
        score = sum(sorted((f["weight"] for f in fs), reverse=True)[:5])
        prop_warn = [f for f in fs if f["kind"] == "warning" and f["ref"]["code"] in ("SV", "TO", "EW", "HU", "HI", "TR", "TI", "HW")]
        wind_meas = [f["ref"]["mag"] for f in fs if f["kind"] == "report" and f["ref"]["kind"] == "wind" and f["ref"]["mag"] and f["ref"]["miles"] <= 12]
        # best measured wind stays gust-comparable: FAWN interval readings are NOT
        # gusts, so they never enter best_mph (they still add their weighted facts
        # to the day score and are named in the findings as interval readings).
        wind_meas += [f["ref"]["peak"] for f in fs if f["kind"] == "station" and f["ref"].get("peak") and f["ref"].get("miles", 99) <= 12
                      and not str(f["ref"].get("station", "")).startswith("FAWN-")]
        best = max(wind_meas) if wind_meas else None
        strength = ("Strong" if (prop_warn and (best or 0) >= 45) or (best or 0) >= 58 or any(f["ref"]["code"] in ("TO","EW","HU","HI") for f in prop_warn)
                    else "Moderate" if prop_warn or (best or 0) >= 39 else "Minor")
        ranked.append({"day": day, "label": fmt_day(dt.date.fromisoformat(day)), "score": round(score, 1),
                       "strength": strength, "best_mph": best, "facts": ids,
                       "is_dol": day == claimed_day, "days_from_dol": (dt.date.fromisoformat(day) - dol).days})
    ranked.sort(key=lambda r: -r["score"])

    # ---- triage measures on the ranked days (date-of-loss lookups): the
    # direction fit, corroboration and antecedent rain computed here, where
    # every station day is in hand, instead of being left for a later layer
    # to reassemble from peaks alone. The policy-period flag rides along
    # when a period was supplied - flagged, never hidden.
    SD = [{d["day"]: d for d in s.get("days", [])} for s in stations]
    for r in ranked:
        day = r["day"]
        if dmg_center: r["direction_fit"] = _day_direction(stations, SD, day, dmg_center)
        r["corroboration"] = _day_corroboration(stations, SD, reps, day)
        pr = [SD[i][day]["rain_prior72"] for i in range(len(stations))
              if day in SD[i] and SD[i][day].get("rain_prior72_days")]
        if pr: r["rain_prior72_max"] = max(pr)
        if pol0 or pol1: r["in_policy_period"] = (not pol0 or day >= pol0) and (not pol1 or day <= pol1)

    # ---- date-of-loss triage table: every day in the window the evidence
    # raises (a warning or statement over the property, a day already in the
    # ranked facts, a notable station day, a heavy-rain day), plus the
    # claimed / noticed / reported days themselves, each with the measures
    # a date-of-loss decision turns on. Built only when a DOL input was
    # supplied, so ordinary claim runs return exactly what they used to.
    # Verdicts stay with the verdict layer; this is the triage table it -
    # and the adjuster - reads first, and losing candidates stay in it.
    dol_block = None
    if dmg_center or noticed or reported or pol0 or pol1 or q.get("dol_mode"):
        anchor_day = noticed or reported or dol_s
        rankmap = {r["day"]: r for r in ranked}
        cand_days = set(by_day)
        for i, s in enumerate(stations):
            for day, d in SD[i].items():
                if d["rain"] >= 1.0 or (d.get("peak") or 0) >= (17 if s["id"].startswith("FAWN-") else 25):
                    cand_days.add(day)
        for extra in (claimed_day, noticed, reported):
            if extra: cand_days.add(extra)
        cands = []
        for day in sorted(cand_days):
            if day < d0.isoformat() or day > d1.isoformat(): continue
            rk = rankmap.get(day)
            # strongest measured wind that day, from any airport station or
            # storm report, WITH its distance - the ranked list's best_mph
            # is a within-12-miles figure and reads None for properties
            # whose whole ring sits beyond 12 miles, which is most of them
            meas = [(SD[i][day]["peak"], stations[i]["miles"]) for i in range(len(stations))
                    if day in SD[i] and SD[i][day].get("peak") and not stations[i]["id"].startswith("FAWN-")]
            meas += [(r["mag"], r["miles"]) for r in reps
                     if r.get("day") == day and r["kind"] == "wind" and r["mag"]]
            best_meas = max(meas, default=None)
            fawn_best = max([(SD[i][day]["peak"], stations[i]["id"], stations[i]["miles"]) for i in range(len(stations))
                             if day in SD[i] and SD[i][day].get("peak") and stations[i]["id"].startswith("FAWN-")],
                            default=None)
            pr = [SD[i][day]["rain_prior72"] for i in range(len(stations))
                  if day in SD[i] and SD[i][day].get("rain_prior72_days")]
            cands.append({"day": day, "label": fmt_day(dt.date.fromisoformat(day)),
                          "days_from_anchor": (dt.date.fromisoformat(day) - dt.date.fromisoformat(anchor_day)).days,
                          "is_claimed_dol": day == claimed_day, "is_noticed": bool(noticed) and day == noticed,
                          "is_reported": bool(reported) and day == reported,
                          "score": rk["score"] if rk else 0.0, "strength": rk["strength"] if rk else None,
                          "best_mph": best_meas[0] if best_meas else None,
                          "best_mph_miles": best_meas[1] if best_meas else None,
                          "fawn_best_mph": fawn_best[0] if fawn_best else None,
                          "warnings": sum(1 for w in warns if w["day"] == day and w["coverage"] == "polygon" and w["code"] != "MA"),
                          "statements": sum(1 for s2 in stmts if s2["day"] == day),
                          "direction_fit": _day_direction(stations, SD, day, dmg_center) if dmg_center else None,
                          "damage_sector": dmg_center,
                          "corroboration": _day_corroboration(stations, SD, reps, day),
                          "rain_max": max([SD[i][day]["rain"] for i in range(len(stations)) if day in SD[i]], default=0.0),
                          "rain_prior72_max": max(pr) if pr else None,
                          "in_policy_period": ((not pol0 or day >= pol0) and (not pol1 or day <= pol1)) if (pol0 or pol1) else None})
        cands.sort(key=lambda c: (-c["score"], c["day"]))
        lines = []
        for c in cands[:12]:
            bits = [f"{c['label']}: score {c['score']:g}"]
            if c["warnings"]: bits.append(f"{c['warnings']} warning(s) covered the property")
            if c["best_mph"]: bits.append(f"best measured wind {c['best_mph']:g} mph ({c['best_mph_miles']:g} mi away)")
            if c["fawn_best_mph"]: bits.append(f"FAWN interval peak {c['fawn_best_mph']:g} mph")
            if c["direction_fit"] is not None:
                bits.append(f"direction fit {round(c['direction_fit'] * 100):g}% of the day's strong wind came from the {c['damage_sector']} side")
            bits.append(f"{c['corroboration']['sources']} source(s) measured notable wind")
            if c["in_policy_period"] is False: bits.append("OUTSIDE the policy period")
            lines.append("; ".join(bits) + ".")
        dol_block = {"anchor": anchor_day,
                     "anchor_kind": "noticed" if noticed else "reported" if reported else "date of loss",
                     "claimed_dol": claimed_day, "noticed": noticed or None, "reported": reported or None,
                     "damage_side": q.get("damage_side") or None, "damage_sector": dmg_center,
                     "policy_start": pol0 or None, "policy_end": pol1 or None,
                     "window": {"from": d0.isoformat(), "to": d1.isoformat()},
                     "candidates": cands, "summary": lines}

    # ---- plain-English findings (fixed rules, no AI)
    findings = []
    top = [r for r in ranked if r["score"] >= 3][:3]
    for r in top:
        fs = [f for f in facts if f["id"] in r["facts"]]
        w = [f for f in fs if f["kind"] == "warning" and f["weight"] >= 7]
        rep_w = sorted([f for f in fs if f["kind"] == "report" and f["ref"]["kind"] in ("wind", "hail", "tornado")],
                       key=lambda f: -(f["weight"]))
        st = sorted([f for f in fs if f["kind"] == "station" and f["ref"].get("peak")
                     and not str(f["ref"].get("station", "")).startswith("FAWN-")], key=lambda f: -f["ref"]["peak"])
        mz = sorted([f for f in fs if f["kind"] == "station" and f["ref"].get("peak")
                     and str(f["ref"].get("station", "")).startswith("FAWN-")], key=lambda f: -f["ref"]["peak"])
        bits = []
        if w: bits.append(f"{len(w)} NWS warning{'s' if len(w) > 1 else ''} covered the property [{', '.join(f['id'] for f in w)}]")
        if rep_w:
            f = rep_w[0]; rr = f["ref"]
            bits.append(f"the strongest nearby storm report was a {nice_type(rr['type'])}"
                        + (f" {rr['mag']:g} {rr['unit'].lower()}" if rr['mag'] is not None else "")
                        + f" at {rr['miles']} mi [{f['id']}]")
        if st:
            f = st[0]
            bits.append(f"the highest airport reading was {f['ref']['peak']} mph at {f['ref']['station']} [{f['id']}]")
        if mz:
            f = mz[0]
            bits.append(f"the FAWN mesonet station {f['ref']['station']} ({f['ref']['miles']} mi away) recorded a peak 15-min interval wind of {f['ref']['peak']} mph (an interval reading, not a gust) [{f['id']}]")
        when = "the date of loss" if r["is_dol"] else (f"{abs(r['days_from_dol'])} day{'s' if abs(r['days_from_dol']) != 1 else ''} "
                                                      + ("before" if r["days_from_dol"] < 0 else "after") + " the date of loss")
        findings.append(f"{r['label']} ({when}) ranks as a {r['strength'].lower()} event: " + "; ".join(bits) + ".")
    dol_rank = next((r for r in ranked if r["is_dol"]), None)
    if dol_rank and dol_rank not in top:
        fs = [f for f in facts if f["id"] in dol_rank["facts"]]
        findings.append(f"On the date of loss ({dol_rank['label']}) the records show: "
                        + " ".join(f"{f['text']} [{f['id']}]" for f in fs[:3]))
    if not top:
        findings.append("No significant wind, hail or tornado event was found in the window. Consider widening the radius or the dates.")

    # ---- corroboration layers (SPC / CoCoRaHS): narrative only, by design -
    # they change no fact, weight, score or verdict; they tell the reader
    # what the independent archives and the neighborhood gauges add.
    spc_by_day = {}
    for r in spc: spc_by_day.setdefault(r["day"], []).append(r)
    for day in sorted(spc_by_day):
        rs = spc_by_day[day]
        winds = [r for r in rs if r["kind"] == "wind" and r["mag"]]
        top_bit = ""
        if winds:
            t = max(winds, key=lambda r: r["mag"])
            top_bit = f"; strongest wind report {t['mag']:g} mph at {t['city']} ({t['miles']} mi away)"
        findings.append(f"Corroboration - SPC national archive: the NOAA Storm Prediction Center's national "
                        f"storm-report file independently carries {len(rs)} report(s) for {fmt_day(dt.date.fromisoformat(day))} "
                        f"within {radius:g} mi of the property{top_bit}. Reports already in the NWS local list are "
                        f"counted once, there; this layer changes no score.")
    for cd in coco["days"]:
        if cd["max_within_10mi"] is not None and cd["max_within_10mi"] >= 1.0:
            g = cd["nearest"][0]
            findings.append(f"Neighborhood rain - CoCoRaHS citizen gauges: up to {cd['max_within_10mi']:.2f} in of rain was "
                            f"reported within 10 mi of the property on the morning of {fmt_day(dt.date.fromisoformat(cd['day']))} "
                            f"({COCORAHS_KIND}); the nearest reporting gauge, {g['name']} ({g['id']}), {g['miles']} mi away, "
                            f"reported {g['precip']:.2f} in. Rain only - these gauges do not measure wind.")

    out_query = {k: q.get(k, "") for k in ("client", "claim", "policy", "carrier", "address", "dol", "peril", "denial", "position")}
    out_query |= {"lookback": back, "lookahead": ahead, "radius": radius, "from": d0.isoformat(), "to": d1.isoformat()}
    for k in ("noticed", "reported", "damage_side", "policy_start", "policy_end", "claimed_dol"):
        if q.get(k): out_query[k] = q[k]
    return {
        "made": dt.datetime.now().isoformat(timespec="seconds"),
        "query": out_query,
        "place": place, "warnings": warns, "statements": stmts, "reports": reps,
        "spc_reports": spc, "cocorahs": coco, "rwis": rwis,
        "stations": [{k: s.get(k) for k in ("id", "name", "miles", "lat", "lon", "days", "ghcn")} for s in stations],
        "facts": facts, "ranked": ranked, "dol_scan": dol_block, "findings": findings, "errors": errors, "verification": verification,
        "sources": [
            "NWS storm-based warnings (polygons), archived by Iowa Environmental Mesonet: https://mesonet.agron.iastate.edu/request/gis/watchwarn.phtml",
            "NWS Special Weather Statements (advisories) with drawn polygon areas, served in bulk by Iowa Environmental Mesonet: https://mesonet.agron.iastate.edu/request/gis/sps.phtml",
            "NWS zone warnings by point, Iowa Environmental Mesonet VTEC service",
            "NWS Local Storm Reports, archived by Iowa Environmental Mesonet: https://mesonet.agron.iastate.edu/request/gis/lsrs.phtml",
            "NOAA/FAA ASOS airport observations, archived by Iowa Environmental Mesonet: https://mesonet.agron.iastate.edu/request/download.phtml",
            "FAWN mesonet stations (Florida Automated Weather Network, University of Florida/IFAS), 15-minute observations at 10 m - interval wind readings, not gusts; no NOAA official record exists for these stations: https://fawn.ifas.ufl.edu/data/fawnpub/",
            "Address location: U.S. Census Bureau geocoder; NWS office and time zone: api.weather.gov",
            "Verification: NOAA NCEI Global Historical Climatology Network daily records (GHCN-Daily), https://www.ncei.noaa.gov/access/services/data/v1, and the original NWS warning text",
            "NOAA Storm Prediction Center daily storm reports (national archive; corroboration layer - reports are counted in the NWS local list above, never twice): https://www.spc.noaa.gov/climo/reports/",
            "CoCoRaHS citizen rain gauges (Community Collaborative Rain, Hail & Snow Network), daily precipitation via Iowa Environmental Mesonet; data CC BY 4.0, source acknowledged per the CoCoRaHS data-use policy: https://www.cocorahs.org/Content.aspx?page=datausagepolicy",
            ("FDOT road-weather stations (RWIS), via Iowa Environmental Mesonet network list: checked - nearest station "
             + (f"{rwis['name']} ({rwis['id']}), {rwis['miles']} mi away." if rwis else "could not be determined.")),
        ],
    }

def scan_dol(q, progress=lambda m: None):
    """Date-of-loss lookup mode - the way a contested date is actually found.

    Anchors the window on the day the insured first NOTICED the damage (or
    the reported date, or the claimed date of loss) and scans BACKWARD: to
    30 days before the policy start when a policy period is given (so the
    boundary days are visible and flagged, not silently cut), else a full
    year back. One build() pass covers the whole window - the station
    archives are pulled per station per month through the cache, so the
    wide window costs little more than a narrow one - and the result's
    facts["dol_scan"] table ranks every day the evidence raises, each with
    its direction fit, corroboration, antecedent rain and policy-period
    flag. The claimed date of loss is carried through as claimed_dol, so
    its facts and rows are still marked as the date of loss; the narrative
    draft is not the scan's product, the candidate table is."""
    anchor = q.get("noticed") or q.get("reported") or q["dol"]
    a = dt.date.fromisoformat(anchor)
    floor = a - dt.timedelta(days=int(q.get("scan_days") or 370))
    start = floor
    if q.get("policy_start"):
        start = max(floor, dt.date.fromisoformat(q["policy_start"]) - dt.timedelta(days=30))
    q2 = dict(q)
    q2["dol"] = anchor
    q2["claimed_dol"] = q.get("claimed_dol") or q["dol"]
    q2["lookback"] = (a - start).days
    q2["lookahead"] = int(q.get("lookahead") or 3)
    q2["dol_mode"] = True
    return build(q2, progress)

# ------------------------------------------------------------------ local model draft
PERIL_WORDS = {
    "wind": "wind damage (a covered peril) and any rain that entered through an opening the wind created",
    "wind-driven rain": "wind that damaged the building and let rain in",
    "hail": "hail damage",
    "tornado": "tornado or severe wind damage",
    "hurricane": "hurricane wind damage",
    "water": "sudden water damage",
    "flood": "flood or surface water",
}

MONTHS_ = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
def position_days(text, dol):
    """Dates the adjuster names in his position ("July 10, 2026", "7/10/26") -> ['2026-07-10']."""
    out, year = [], int(dol[:4])
    for m in re.finditer(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", text):
        mo = m.group(1)[:3].lower()
        if mo in MONTHS_:
            try: out.append(dt.date(int(m.group(3) or year), MONTHS_.index(mo) + 1, int(m.group(2))).isoformat())
            except ValueError: pass
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text):
        y = int(m.group(3) or year); y = y + 2000 if y < 100 else y
        try: out.append(dt.date(y, int(m.group(1)), int(m.group(2))).isoformat())
        except ValueError: pass
    return list(dict.fromkeys(out))

def prompt_for(facts):
    q = facts["query"]
    focus = position_days(q.get("position") or "", q["dol"])
    top_days = focus or [r["day"] for r in facts["ranked"][:3]]
    keep = [f for f in facts["facts"] if f["day"] in top_days or f["day"] == q["dol"]]
    keep.sort(key=lambda f: (-f["weight"]))
    keep = sorted(keep[:32], key=lambda f: (f["day"], int(f["id"][1:])))
    lines = "\n".join(f"[{f['id']}] {f['text']}" for f in keep)
    rank = "\n".join(f"- {r['label']}: {r['strength']}" + (" (date of loss)" if r["is_dol"] else "") for r in facts["ranked"][:3])
    if focus:
        rank += "\nThe adjuster's position is about: " + ", ".join(fmt_day(dt.date.fromisoformat(d)) for d in focus) + ". Build the argument on those dates."
    finds = "\n".join(f"- {x}" for x in facts["findings"])
    system = (
        "You write the weather section of a report for a Florida licensed public adjuster who represents the "
        "policyholder. Use ONLY the numbered facts provided. Every sentence that states a date, time, speed, size, "
        "distance or amount must end with the fact number in brackets, like [F3]. Copy numbers exactly from the "
        "facts; never invent, combine or round them. Do not say coverage exists or that the carrier is wrong about "
        "the law; say what the weather records show and how they bear on the carrier's stated reason. Weather records "
        "show that a peril was present; never say they prove damage or contradict the carrier. Name each station exactly "
        "as the fact you cite names it. Plain, "
        "professional language, short paragraphs, no introduction or sign-off. Under 350 words."
    )
    user = (
        f"Insured: {q.get('client') or 'the insured'}. Property: {facts['place']['matched']}. "
        f"Date of loss: {q['dol']}. Window reviewed: {q['from']} to {q['to']}, storm reports within {q['radius']:g} miles.\n"
        f"Our position: the loss was caused by {PERIL_WORDS.get(q['peril'], q['peril'])}.\n"
        + (f"The adjuster's position in his own words (argue this, using only the facts; where the facts cannot show part of it, say it must be confirmed by inspection): \"{q['position'].strip()[:900]}\"\n" if (q.get('position') or '').strip() else "")
        + 
        f"The carrier's stated reason for denial: \"{(q.get('denial') or 'not provided').strip()[:900]}\"\n\n"
        f"Strongest days (ranked by fixed rules):\n{rank}\n\nKey findings already verified:\n{finds}\n\nFACTS:\n{lines}\n\n"
        "Example of the required style: \"On Jul 1, 2026, the NWS issued a Severe Thunderstorm Warning whose "
        "warning area covered the property [F1].\"\n\n"
        "Write exactly three sections with these exact headings, each on its own line:\n"
        "What the weather records show\n"
        "How this answers the carrier's reason\n"
        "What to confirm next\n"
    )
    return system, user

def ollama_models(base):
    try:
        d = get_json(base.rstrip("/") + "/api/tags", timeout=2)
        return [m["name"] for m in d.get("models", [])]
    except Exception:
        return None

def draft(facts, base, model):
    system, user = prompt_for(facts)
    body = {"model": model, "stream": False, "think": False,
            "options": {"temperature": 0.2, "num_ctx": 8192, "num_predict": 1200, "repeat_penalty": 1.12},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    raw = get(base.rstrip("/") + "/api/chat", timeout=600, headers={"Content-Type": "application/json"},
              data=json.dumps(body).encode())
    text = json.loads(raw.decode())["message"]["content"]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = text.replace("**", "").replace("### ", "").replace("## ", "").replace("# ", "")
    for h in HEADS:  # normalize heading case/punctuation ("What The Weather Records Show:" -> exact heading)
        text = re.sub(r"(?im)^[\W_]*" + re.escape(h).replace("'", "['’]") + r"[\W_]*$", h, text)
    text = re.sub(r"\((F\d+(?:\s*,\s*F\d+)*)\)", r"[\1]", text)
    i = text.find("What the weather records show")
    if i > 0: text = text[i:]
    text = text.strip()
    if not usable(text):
        fallback = rule_draft(facts)
        flags = [{"type": "model", "value": "", "context": "The local model's answer was not usable (too short or repeating), so this is the rule-based draft built from the key findings. Try again, or try another model."}]
        return fallback, flags + check(fallback, facts)
    return text, check(text, facts)

HEADS = ("What the weather records show", "How this answers the carrier's reason", "What to confirm next")

def usable(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    body = [l for l in lines if l.rstrip(":") not in HEADS]
    words = sum(len(l.split()) for l in body)
    return words >= 80 and len(set(body)) >= max(3, int(len(body) * 0.7)) and "[F" in text

NEXT = {
    "wind": ["Inspect the openings the water came through (door and window frames, tracks, seals, glazing) for wind damage such as racking, bent tracks, displaced weatherstripping or cracked glass, and photograph it.",
             "Ask the insured when the leaking started and whether they noticed anything during or after the strongest storm date listed above.",
             "If the carrier disputes the weather, order certified NOAA records (NCEI) or a forensic meteorology report for the strongest date."],
    "hail": ["Document hail marks on soft metals (vents, AC fins, gutters) and on the roof covering, with a scale in each photo.",
             "Match the hail size and date above to the damage pattern; ask the insured when they first noticed it.",
             "If disputed, order certified NOAA records (NCEI) or a forensic meteorology hail report."],
}
NEXT["wind-driven rain"] = NEXT["tornado"] = NEXT["hurricane"] = NEXT["wind"]

def best_fact(r, by_id):
    for i in r["facts"]:
        ref = by_id[i].get("ref") or {}
        if ref.get("peak") == r["best_mph"] or ref.get("mag") == r["best_mph"]:
            return i
    return r["facts"][0]

def rule_draft(facts):
    """A plain, fact-cited draft built by fixed rules - used when the model output is unusable, or as a starting point."""
    q, ranked = facts["query"], facts["ranked"]
    by_id = {f["id"]: f for f in facts["facts"]}
    focus = position_days(q.get("position") or "", q["dol"])
    top = [r for r in ranked if r["score"] >= 3][:2]
    finds = facts["findings"][:3]
    if focus:
        labels = [fmt_day(dt.date.fromisoformat(d)) for d in focus]
        top = [r for r in ranked if r["day"] in focus][:1] or top
        finds = [x for x in facts["findings"] if any(x.startswith(l) for l in labels)] or finds
    p1 = " ".join(finds)
    p2 = ""
    if top:
        r = top[0]
        w = [i for i in r["facts"] if by_id[i]["kind"] == "warning" and by_id[i]["weight"] >= 7]
        when = "on the date of loss" if r["is_dol"] else f"{abs(r['days_from_dol'])} days {'before' if r['days_from_dol'] < 0 else 'after'} the reported date of loss"
        p2 = (f"The carrier's reason rests on the absence of a covered peril. The public weather record shows a "
              f"{r['strength'].lower()} weather event at the property's location on {r['label']}, {when}"
              + (f", with NWS warnings covering the property [{', '.join(w)}]" if w else "")
              + (f" and measured wind up to {int(r['best_mph'])} mph within 12 miles [{best_fact(r, by_id)}]" if r["best_mph"] else "")
              + ". Whether that event created the opening is a question for the physical inspection; "
              "the weather records show the peril was present at the property during the period reviewed.")
    if (q.get("position") or "").strip():
        p2 = "Our position: " + q["position"].strip().rstrip(".") + ". " + p2
    nxt = NEXT.get(q.get("peril"), ["Confirm the physical damage matches the date and type of event above.",
                                     "If disputed, order certified NOAA records (NCEI) for the key dates."])
    return ("What the weather records show\n" + p1 + "\n\nHow this answers the carrier's reason\n" + (p2 or "No significant event was found in this window.")
            + "\n\nWhat to confirm next\n" + "\n".join("- " + x for x in nxt))

NUM = re.compile(r"\d+(?:\.\d+)?")
RISKY = ["coverage exists", "is covered", "must pay", "bad faith", "guarantee", "certainly", "definitely",
         "prove", "undeniabl", "without a doubt", "clearly caused", "contradict", "disprove", "refute",
         "establishes that", "demonstrates that the wind", "confirms that", "records confirm", "reports confirm",
         "confirm an opening", "confirm that the", "prior correspondence"]
THRESH = re.compile(r"(?:exceed(?:ing|s|ed)?|over|above|more than|greater than|at least|in excess of)\s+(\d+(?:\.\d+)?)\s*(?:mph|miles per hour)", re.I)

def allowed_numbers(facts):
    blob = json.dumps(facts["query"]) + " " + json.dumps(facts["place"]) + " " + " ".join(f["text"] for f in facts["facts"])
    blob += " " + " ".join(r["label"] for r in facts["ranked"])
    nums = set()
    for n in NUM.findall(blob):
        nums.add(n); nums.add(n.lstrip("0") or "0")
        if "." in n: nums.add(n.rstrip("0").rstrip("."))
    return nums

def _nums(t):
    out = set()
    for n in NUM.findall(t):
        out.add(n); out.add(n.lstrip("0") or "0")
        if "." in n: out.add(n.rstrip("0").rstrip("."))
    return out

def check(text, facts):
    """Flag: numbers not in the facts the sentence cites, sentences with numbers but no [F#], unknown fact numbers, strong wording."""
    text = re.sub(r"\((F\d+(?:\s*,\s*F\d+)*)\)", r"[\1]", text)
    by_id = {f["id"]: f for f in facts["facts"]}
    general = _nums(json.dumps(facts["query"]) + " " + json.dumps(facts["place"]) + " "
                    + " ".join(str(abs(r["days_from_dol"])) + " " + r["label"] for r in facts["ranked"]))
    everything = allowed_numbers(facts)
    flags = []
    protected = re.sub(r"\b(St|Dr|Mr|Mrs|Ms|No|Ave|Blvd|Rd|Ln|Ct|Hwy|Mt|Ft|approx|vs|Inc|Co)\.", lambda m: m.group(1) + "\u2024", text)
    sentences = [s.strip().replace("\u2024", ".") for s in re.split(r"(?<=[.!?])\s+(?![\[(]F\d)|\n+", protected) if s.strip()]
    for s in sentences:
        cited = re.findall(r"F\d+", " ".join(re.findall(r"\[([^\]]*F\d+[^\]]*)\]", s)))
        body = re.sub(r"\[[^\]]*F\d+[^\]]*\]", " ", s)
        found = [n for n in NUM.findall(body)]
        for fid in cited:
            if fid not in by_id:
                flags.append({"type": "fact", "value": fid, "context": s[:180]})
        if not found: continue
        # clause by clause: numbers written just before a citation must be in THAT citation's facts
        groups = []  # [start, end, ids] - back-to-back citations like [F31][F43] count as one
        for cm in re.finditer(r"\[([^\]]*F\d+[^\]]*)\]", s):
            ids_ = re.findall(r"F\d+", cm.group(1))
            if groups and not s[groups[-1][1]:cm.start()].strip(" ,;&and"):
                groups[-1][1] = cm.end(); groups[-1][2] += ids_
            else:
                groups.append([cm.start(), cm.end(), ids_])
        if len(groups) > 1:
            start = 0
            for i, (g0, g1, gids) in enumerate(groups):
                seg = s[start:g0]
                if i == len(groups) - 1: seg += s[g1:]
                ids = [c for c in gids if c in by_id]
                spool = set(general)
                for c in ids: spool |= _nums(by_id[c]["text"])
                for n in NUM.findall(seg):
                    sh = n.lstrip("0") or "0"
                    if ids and n not in spool and sh not in spool and not (n.isdigit() and int(n) <= 12):
                        flags.append({"type": "number", "value": n, "context": f"is not in {', '.join(ids)}, the fact cited right after it: {seg.strip()[:140]}"})
                start = g1
        pool = set(general)
        for fid in cited:
            if fid in by_id: pool |= _nums(by_id[fid]["text"])
        for n in found:
            short = n.lstrip("0") or "0"
            if n in pool or short in pool: continue
            if n.isdigit() and int(n) <= 12 and not cited: continue
            if cited:
                where = "is not in the fact(s) it cites" if (n in everything or short in everything) else "is not in any fact"
                flags.append({"type": "number", "value": n, "context": f"{where}: {s[:160]}"})
            elif not (n.isdigit() and int(n) <= 12):
                flags.append({"type": "uncited" if (n in everything or short in everything) else "number", "value": n,
                              "context": ("no fact reference: " if (n in everything or short in everything) else "is not in any fact: ") + s[:160]})
    # station named next to a fact that is about a different station; "over N mph" not backed by the cited facts
    st_names = {}
    for f in facts["facts"]:
        r = f.get("ref") or {}
        if f["kind"] == "station": st_names[r.get("station")] = True
    for s in sentences:
        cited = [c for c in re.findall(r"F\d+", " ".join(re.findall(r"\[([^\]]*F\d+[^\]]*)\]", s))) if c in by_id]
        if not cited: continue
        ctext = " ".join(by_id[c]["text"] for c in cited)
        for sid in st_names:
            if sid and re.search(r"\bK?" + re.escape(sid) + r"\b", s) and not re.search(r"\bK?" + re.escape(sid) + r"\b", ctext):
                flags.append({"type": "station", "value": sid, "context": f"names {sid} but the cited fact is about a different station: {s[:150]}"})
        if re.search(r"\bsustained\b", s, re.I) and "sustained" not in ctext.lower() and "gust" in ctext.lower():
            flags.append({"type": "threshold", "value": "sustained vs gust",
                          "context": f"calls it sustained wind, but the cited fact is a gust: {s[:140]}"})
        for m in THRESH.finditer(s):
            n = float(m.group(1))
            for c in cited:
                mph = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*mph", by_id[c]["text"])]
                if mph and max(mph) < n:
                    flags.append({"type": "threshold", "value": f"{m.group(0)} / {c}",
                                  "context": f"{c} tops out at {max(mph):g} mph: {s[:140]}"})
    last = [l.strip() for l in text.strip().splitlines() if l.strip()]
    if last and not re.search(r"[.!?\])\"”:]$", last[-1]):
        flags.append({"type": "cutoff", "value": "", "context": "the text stops mid-sentence: " + last[-1][-120:]})
    low = text.lower()
    for w in RISKY:
        if re.search(r"\b" + re.escape(w), low):
            flags.append({"type": "wording", "value": w, "context": "strong or legal wording; soften or confirm"})
    # collapse duplicates
    seen, out = set(), []
    for f in flags:
        k = (f["type"], f["value"], f["context"][:60])
        if k not in seen: seen.add(k); out.append(f)
    return out


def judge(text, facts, base, model, limit=14, method="decide"):
    """Ask the local model, one sentence at a time: do the cited facts support this sentence?
    method="decide": OpenJev-style pick-one-letter with a confidence (fast). method="explain": JSON verdict + reason."""
    text = re.sub(r"\((F\d+(?:\s*,\s*F\d+)*)\)", r"[\1]", text)
    by_id = {f["id"]: f for f in facts["facts"]}
    protected = re.sub(r"\b(St|Dr|Mr|Mrs|Ms|No|Ave|Blvd|Rd|Ln|Ct|Hwy|Mt|Ft|approx|vs|Inc|Co)\.", lambda m: m.group(1) + "\u2024", text)
    sents = [x.strip().replace("\u2024", ".") for x in re.split(r"(?<=[.!?])\s+(?![\[(]F\d)|\n+", protected) if x.strip()]
    out = []
    for s in sents:
        cited = [c for c in re.findall(r"F\d+", " ".join(re.findall(r"\[([^\]]*F\d+[^\]]*)\]", s))) if c in by_id]
        if not cited: continue
        if len(out) >= limit: break
        ftxt = "\n".join(f"[{c}] {by_id[c]['text']}" for c in cited)
        if method == "decide":
            import claim_decide
            bare = re.sub(r"\s*\[[^\]]*F\d+[^\]]*\]", "", s)
            try:
                r = claim_decide.check_sentence(bare, ftxt, base, model, get)
                out.append({"sentence": s, "cited": cited, "verdict": r["verdict"], "why": r["why"], "p": r["p"],
                            "confidence": r["confidence"]})
            except Exception as e:
                out.append({"sentence": s, "cited": cited, "verdict": "unclear", "why": f"checker error: {e}"[:200]})
            continue
        prompt = ("You check one sentence against the facts it cites. Answer with JSON only: "
                  '{"verdict": "supported" | "partly" | "not supported", "why": "one short sentence"}.\n'
                  "supported = every date, time, number, place and station in the sentence matches the facts. "
                  "partly = the main point matches but a detail (station name, number, wording like 'exceeding') does not, "
                  "or the sentence claims more than the facts show. not supported = the facts do not say this.\n\n"
                  "FACTS:\n" + ftxt + "\n\nSENTENCE:\n" + re.sub(r"\s*\[[^\]]*F\d+[^\]]*\]", "", s))
        body = {"model": model, "stream": False, "think": False, "format": "json",
                "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 120},
                "messages": [{"role": "user", "content": prompt}]}
        try:
            raw = get(base.rstrip("/") + "/api/chat", timeout=120, headers={"Content-Type": "application/json"},
                      data=json.dumps(body).encode())
            ans = json.loads(json.loads(raw.decode())["message"]["content"])
            v = str(ans.get("verdict", "")).lower().strip()
            v = "supported" if v.startswith("support") else "not supported" if v.startswith("not") else "partly" if v.startswith("part") else "unclear"
            out.append({"sentence": s, "cited": cited, "verdict": v, "why": str(ans.get("why", ""))[:240]})
        except Exception as e:
            out.append({"sentence": s, "cited": cited, "verdict": "unclear", "why": f"checker error: {e}"[:200]})
    return out


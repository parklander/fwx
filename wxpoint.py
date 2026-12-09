"""Point forecast for an area: Open-Meteo (ECCC GEM models) hourly weather, plus hourly FFMC, ISI and FWI.

Hourly fire weather is computed here, not taken from CWFIS: it starts from CWFIS's daily FFMC at noon
yesterday and steps the hourly FFMC (Van Wagner 1977, as in the cffdrs package's hffmc) through
Open-Meteo's hourly temperature, RH, wind and rain. ISI and FWI then use that hourly FFMC with the
hourly wind and CWFIS's daily BUI for that day (the last CWFIS BUI is held past the end of its forecast).
"""
import json
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("wxpoint")

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
MODEL = "gem_seamless"  # ECCC: HRDPS near term, then RDPS, then GDPS
HOURLY = ["temperature_2m", "relative_humidity_2m", "precipitation", "snowfall", "wind_speed_10m",
          "wind_direction_10m", "wind_gusts_10m", "weather_code"]
DAILY = ["weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_sum", "sunrise", "sunset"]

_session = requests.Session()
_cache, _lock = {}, threading.Lock()   # (lat, lon) -> (fetched epoch, data)

# Last good forecast per point, on disk so it survives restarts. app.py sets this to data/openmeteo.
CACHE_DIR = None
FRESH_S = 65 * 60          # the hourly refresh keeps every area inside this, so pages never wait on Open-Meteo
STALE_MAX_S = 48 * 3600    # a cached forecast older than this isn't shown (past_days=1 + 7 days still covers it)
REFRESH_MIN = 60           # background refresh of every area's point
RETRY_MIN = 10             # ...and how soon to try again after a failed cycle
BACKOFF_S = 300            # after an upstream failure, page requests use the cache for this long without retrying
_down_until = 0.0
status = {"last_try": None, "last_ok": None, "points": 0, "failed": 0, "reason": None}


class Unavailable(Exception):
    pass


def _key(lat, lon):
    return (round(lat, 3), round(lon, 3))


def _path(key):
    return CACHE_DIR / f"{key[0]:.3f}_{key[1]:.3f}.json" if CACHE_DIR else None


def reason(e):
    """Short words for a failed call: '503 The service is overloaded', 'timed out', ..."""
    r = getattr(e, "response", None)
    if r is not None:
        try:
            why = (r.json() or {}).get("reason")
        except ValueError:
            why = None
        return f"{r.status_code} {why or r.reason}".strip()
    if isinstance(e, requests.Timeout):
        return "timed out"
    if isinstance(e, requests.ConnectionError):
        return "connection failed"
    return str(e)[:120]


def _fetch(lat, lon):
    r = _session.get(OPEN_METEO, timeout=25, params={
        "latitude": lat, "longitude": lon, "models": MODEL, "timezone": "auto",
        "past_days": 1, "forecast_days": 7, "wind_speed_unit": "kmh",
        "hourly": ",".join(HOURLY), "daily": ",".join(DAILY)})
    r.raise_for_status()
    data = r.json()
    if data.get("error") or "hourly" not in data:
        raise ValueError(data.get("reason") or "no hourly data in the response")
    return data


def _store(key, data):
    t = time.time()
    with _lock:
        _cache[key] = (t, data)
    path = _path(key)
    if path:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched": t, "data": data}))
            tmp.replace(path)
        except OSError as e:
            log.warning("Open-Meteo cache write %s: %s", path, e)
    return t


def _cached(key):
    with _lock:
        hit = _cache.get(key)
    if hit:
        return hit
    path = _path(key)
    if path and path.exists():
        try:
            doc = json.loads(path.read_text())
            hit = (doc["fetched"], doc["data"])
            with _lock:
                _cache[key] = hit
            return hit
        except (OSError, ValueError, KeyError):
            pass
    return None


def point(lat, lon):
    """Open-Meteo GEM forecast for a point: yesterday plus 7 days, hourly and daily, local time.

    Returns (data, fetched_epoch, problem). Serves the cache while it is fresh (the hourly refresh keeps it so);
    otherwise tries Open-Meteo once, and if that fails serves the last good forecast (up to STALE_MAX_S old) with
    problem set to why. Raises Unavailable when there is nothing usable.
    """
    global _down_until
    key = _key(lat, lon)
    hit = _cached(key)
    age = time.time() - hit[0] if hit else None
    if hit and age < FRESH_S:
        return hit[1], hit[0], None
    problem = None
    if time.time() >= _down_until:
        try:
            data = _fetch(lat, lon)
            return data, _store(key, data), None
        except Exception as e:
            problem = reason(e)
            _down_until = time.time() + BACKOFF_S
            log.warning("Open-Meteo %s,%s: %s", lat, lon, problem)
    else:
        problem = status.get("reason") or "not answering"
    if hit and age < STALE_MAX_S:
        return hit[1], hit[0], problem
    raise Unavailable(problem or "no forecast cached")


def open_meteo(lat, lon):
    """The forecast data only (cached or stale), for callers that don't care how old it is."""
    return point(lat, lon)[0]


def refresh_all(areas, stop=None):
    """Fetch every area's point now, with retries. Gives up on the cycle after 3 points fail in a row
    (Open-Meteo is down; no sense hammering it). Updates `status`."""
    pts = list(dict.fromkeys(_key(a["lat"], a["lon"]) for a in areas if a.get("lat") is not None))
    failed, run, why = 0, 0, None
    for n, (lat, lon) in enumerate(pts):
        if stop is not None and stop.is_set():
            return
        if run >= 3:
            failed += len(pts) - n
            break
        ok = False
        for wait in (0, 5, 30):
            if wait and stop is not None and stop.wait(wait):
                return
            try:
                _store((lat, lon), _fetch(lat, lon))
                ok = True
                break
            except Exception as e:
                why = reason(e)
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code is not None and 400 <= code < 500 and code != 429:
                    break  # our request is wrong; retrying won't help
        if ok:
            run = 0
        else:
            failed, run = failed + 1, run + 1
        time.sleep(1)  # be polite: ~one call a second
    now = time.time()
    status.update(last_try=now, points=len(pts), failed=failed, reason=why if failed else None)
    if not failed:
        status["last_ok"] = now
        global _down_until
        _down_until = 0.0
    else:
        log.warning("Open-Meteo refresh: %d of %d points failed (%s)", failed, len(pts), why)


def oldest_cache_age():
    """Hours since the oldest cached point was fetched (None if nothing cached)."""
    with _lock:
        ts = [t for t, _ in _cache.values()]
    return (time.time() - min(ts)) / 3600 if ts else None


def loop(stop, areas_fn):
    stop.wait(20)
    while not stop.is_set():
        try:
            refresh_all(areas_fn(), stop)
        except Exception:
            log.exception("Open-Meteo refresh")
        stop.wait((REFRESH_MIN if not status.get("failed") else RETRY_MIN) * 60)


# ---- FWI System, hourly FFMC ------------------------------------------------------------------------

def hourly_ffmc(ffmc_prev, t, rh, ws, rain):
    """One hour of the hourly FFMC (Van Wagner 1977; cffdrs hffmc)."""
    rh = min(max(rh, 0.0), 100.0)
    ws = max(ws, 0.0)
    rain = max(rain, 0.0)
    mo = 147.27723 * (101.0 - ffmc_prev) / (59.5 + ffmc_prev)
    if rain > 0:
        add = 42.5 * rain * math.exp(-100.0 / (251.0 - mo)) * (1.0 - math.exp(-6.93 / rain))
        if mo > 150:
            add += 0.0015 * (mo - 150.0) ** 2 * math.sqrt(rain)
        mo = min(mo + add, 250.0)
    ed = 0.942 * rh ** 0.679 + 11.0 * math.exp((rh - 100.0) / 10.0) + 0.18 * (21.1 - t) * (1.0 - math.exp(-0.115 * rh))
    ew = 0.618 * rh ** 0.753 + 10.0 * math.exp((rh - 100.0) / 10.0) + 0.18 * (21.1 - t) * (1.0 - math.exp(-0.115 * rh))
    if mo > ed:
        k0 = 0.424 * (1.0 - (rh / 100.0) ** 1.7) + 0.0694 * math.sqrt(ws) * (1.0 - (rh / 100.0) ** 8)
        kd = k0 * 0.0579 * math.exp(0.0365 * t)
        m = ed + (mo - ed) * 10.0 ** (-kd)
    elif mo < ew:
        k1 = 0.424 * (1.0 - ((100.0 - rh) / 100.0) ** 1.7) + 0.0694 * math.sqrt(ws) * (1.0 - ((100.0 - rh) / 100.0) ** 8)
        kw = k1 * 0.0579 * math.exp(0.0365 * t)
        m = ew - (ew - mo) * 10.0 ** (-kw)
    else:
        m = mo
    return min(max(59.5 * (250.0 - m) / (147.27723 + m), 0.0), 101.0)


def isi(ffmc, ws):
    m = 147.27723 * (101.0 - ffmc) / (59.5 + ffmc)
    ff = 91.9 * math.exp(-0.1386 * m) * (1.0 + m ** 5.31 / 4.93e7)
    return 0.208 * math.exp(0.05039 * ws) * ff


def fwi(isi_v, bui):
    fd = 0.626 * bui ** 0.809 + 2.0 if bui <= 80 else 1000.0 / (25.0 + 108.64 * math.exp(-0.023 * bui))
    b = 0.1 * isi_v * fd
    return b if b <= 1 else math.exp(2.72 * (0.434 * math.log(b)) ** 0.647)


def hourly_fire(times, temp, rh, ws, rain, cwfis_rows):
    """Hourly FFMC, ISI, FWI over Open-Meteo's hours, started from CWFIS's daily noon FFMC.

    times: local "YYYY-MM-DDTHH:MM" strings. cwfis_rows: cwfis.area_daily rows (date, ffmc, bui, ...).
    Hours before the starting noon get None. Returns (ffmc, isi, fwi, start_label).
    """
    by_day = {r["date"]: r for r in cwfis_rows}
    n = len(times)
    out_f, out_i, out_w = [None] * n, [None] * n, [None] * n
    start = None
    for k, t in enumerate(times):  # first noon with a CWFIS FFMC
        if t.endswith("T12:00") and (by_day.get(t[:10]) or {}).get("ffmc") is not None:
            start = k
            break
    if start is None:
        return out_f, out_i, out_w, None
    f = by_day[times[start][:10]]["ffmc"]
    bui_day, bui = None, None
    for k in range(start, n):
        if k > start:
            if None in (temp[k], rh[k]):
                break
            f = hourly_ffmc(f, temp[k], rh[k], ws[k] or 0.0, rain[k] or 0.0)
        day = times[k][:10]
        # the day's BUI applies from its noon; before noon the previous day's
        bday = day if times[k][11:13] >= "12" else (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        if bday != bui_day:
            row = by_day.get(bday)
            if row and row.get("bui") is not None:
                bui = row["bui"]
            bui_day = bday
        out_f[k] = round(f, 1)
        if ws[k] is not None:
            i = isi(f, ws[k])
            out_i[k] = round(i, 1)
            if bui is not None:
                out_w[k] = round(fwi(i, bui), 1)
    return out_f, out_i, out_w, times[start]


def _utc_ms(times, zone, om_offset):
    """Open-Meteo's local hour strings as UTC epoch ms. Uses the zone's rules (so a DST change inside the
    forecast lands right), shifted to Open-Meteo's own current offset if this machine's time zone data
    disagrees with it (an out-of-date tzdata after a province changes its clocks)."""
    out = [datetime.fromisoformat(t).replace(tzinfo=zone).timestamp() for t in times]
    if om_offset is not None:
        mine = datetime.now(zone).utcoffset().total_seconds()
        out = [x + (mine - om_offset) for x in out]
    return [int(x * 1000) for x in out]


def area_weather(area, cwfis_rows):
    om, fetched, problem = point(area["lat"], area["lon"])
    h = om["hourly"]
    times = h["time"]
    ffmc, isi_h, fwi_h, start = hourly_fire(times, h["temperature_2m"], h["relative_humidity_2m"],
                                            h["wind_speed_10m"], h["precipitation"], cwfis_rows)
    tz = om.get("timezone") or "UTC"
    zone = ZoneInfo(tz)
    hourly = {"time": times, "temp": h["temperature_2m"], "rh": h["relative_humidity_2m"],
              "precip": h["precipitation"], "ws": h["wind_speed_10m"], "wd": h["wind_direction_10m"],
              "gust": h["wind_gusts_10m"], "code": h["weather_code"], "ffmc": ffmc, "isi": isi_h, "fwi": fwi_h,
              # snowfall (cm) is missing from forecasts cached before it was requested
              "snow": h.get("snowfall") or [None] * len(times),
              # each hour as UTC epoch ms, for lining up with the map's hour bar
              "t_utc": _utc_ms(times, zone, om.get("utc_offset_seconds"))}
    d = om["daily"]
    daily = []
    for k, day in enumerate(d["time"]):
        idx = [i for i, t in enumerate(times) if t.startswith(day)]
        pick = lambda key: [hourly[key][i] for i in idx if hourly[key][i] is not None]
        rhs, wss, gus, fws = pick("rh"), pick("ws"), pick("gust"), pick("fwi")
        # direction of the strongest hourly wind of the day
        strongest = max(idx, key=lambda i: hourly["ws"][i] or -1) if idx else None
        daily.append({
            "date": day, "code": d["weather_code"][k], "tmax": d["temperature_2m_max"][k], "tmin": d["temperature_2m_min"][k],
            "precip": d["precipitation_sum"][k], "rh_min": min(rhs) if rhs else None,
            "ws_max": max(wss) if wss else None, "gust_max": max(gus) if gus else None,
            "wd": hourly["wd"][strongest] if strongest is not None else None,
            "fwi_peak": max(fws) if fws else None,
            "sunrise": d["sunrise"][k], "sunset": d["sunset"][k]})
    return {"model": "ECCC GEM via Open-Meteo", "timezone": tz, "now": datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%dT%H:00"),
            "fire_start": start,
            "fetched": datetime.fromtimestamp(fetched, ZoneInfo(tz)).isoformat(timespec="minutes"),
            "stale": problem is not None, "stale_reason": problem,
            "hourly": hourly, "daily": daily}

"""CWFIS fire weather forecast: a map of the CWFIS daily layers and a forecast PDF for each area.

Run:  uvicorn app:app --host 127.0.0.1 --port 8000
"""
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool

import alerts
import cwfis
import cffdrs_log
import fires
import goes
import lightning
import smoke
import status as base_status
import snowdepth
import push
import report_pdf
import rdps
import wxpoint
import obs as obs_mod
import stations as crew_mod
import report as report_mod
import health as health_mod
import usage as usage_mod

ROOT = Path(__file__).resolve().parent
AOI_FILE = ROOT / "aois.json"
DATA = ROOT / "data"  # alert state, push keys and subscriptions (not in git)
MAX_DAYS = 12  # longest report
TZ = ZoneInfo(os.environ.get("FW_TZ", "America/Winnipeg"))  # decides "today" (obs vs forecast) and the issue time


def today():
    return datetime.now(TZ).date()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
snowdepth.HISTORY_FILE = DATA / "snow_history.json"  # a daily sample of snow cover per area
wxpoint.CACHE_DIR = DATA / "openmeteo"  # last good Open-Meteo forecast per area, served when Open-Meteo is down
log_tally = report_mod.LogTally()  # warnings and errors, counted for the weekly report
logging.getLogger().addHandler(log_tally)
log = logging.getLogger("app")
pusher = push.Push(DATA)
wx_alerts = alerts.Alerts(AOI_FILE, DATA / "alerts_state.json", on_new=pusher.notify_alert)
rdps_maps = rdps.Rdps(DATA)
_aoi_list = lambda: json.loads(AOI_FILE.read_text(encoding="utf-8"))["areas"]
smoke_watch = smoke.SmokeWatch(DATA, pusher.notify_alert, _aoi_list, TZ)
_smoke_hook = smoke_watch.check if os.environ.get("FW_SMOKE_PUSH", "1") != "0" else None
bluesky = smoke.BlueSky(DATA, areas_fn=_aoi_list, on_update=_smoke_hook)
eer_plume = smoke.Eer(DATA, areas_fn=_aoi_list, on_update=_smoke_hook)
# regional EER run (finer contours), map layer only for now; FW_EER_REGION="" turns it off
EER_REGION = os.environ.get("FW_EER_REGION", "MB_ON_South")
eer_region = smoke.Eer(DATA, domain=EER_REGION, areas_fn=_aoi_list, name="eer_region") if EER_REGION else None
smoke_watch.sources = [eer_plume, bluesky]


def _fire_push(area, hotspots):
    """New satellite hotspots inside an area's box -> a push to that area's subscribers (if FW_FIRE_PUSH=1)."""
    if os.environ.get("FW_FIRE_PUSH", "0") != "1":
        return
    t = max(h["time"] for h in hotspots)
    when = datetime.fromisoformat(t).astimezone(TZ).strftime("%H:%M")
    n = len(hotspots)
    pusher.notify_alert(area, {"name": "Satellite hotspot" + ("s" if n > 1 else ""),
                               "text": f"{n} new satellite fire detection{'s' if n > 1 else ''} inside the area, latest {when} "
                                       f"({hotspots[-1]['sat']}). Could be a range fire, a burn or a wildfire; check it."})


fire_data = fires.Fires(AOI_FILE, DATA, on_new=_fire_push)


def _lightning_push(area, t, hit):
    """New lightning inside or near an area -> a push to its subscribers (if FW_LTG_PUSH=1)."""
    if os.environ.get("FW_LTG_PUSH", "0") != "1":
        return
    when = t.astimezone(TZ).strftime("%H:%M")
    where = (f"{hit['inside']} inside the area" if hit["inside"] else f"nearest {hit['nearest_km']:.0f} km from the area")
    pusher.notify_alert(area, {"name": "Lightning",
                               "text": f"About {hit['flashes']} flash{'es' if hit['flashes'] != 1 else ''} within "
                                       f"{lightning.NEAR_KM:.0f} km in the 10 min to {when}, {where}. "
                                       f"Watch for holdover fires over the next few days."})


ltg = lightning.Lightning(DATA / "lightning.db", _aoi_list, on_near=_lightning_push)
usage_log = usage_mod.Usage(DATA)
obs_data = obs_mod.Obs()  # current station observations: ECCC (Canada) and Manitoba's fire weather network
DATA.mkdir(parents=True, exist_ok=True)


def _area_centre(area):
    b = area.get("bbox")
    return ((b[1] + b[3]) / 2, (b[0] + b[2]) / 2) if b else (area["lat"], area["lon"])


# logs kept for season review (/review): modelled snow on the ground every 3 h, CWFIS daily obs back to FW_CFFDRS_FROM
snow_log = snowdepth.SnowLog(DATA / "snow.db", _aoi_list, lambda a: obs_data.snow_near(*_area_centre(a)),
                             legacy_file=DATA / "snow_history.json")
fire_log = cffdrs_log.CffdrsLog(DATA / "cffdrs.db", _aoi_list, today)


def _new_station_notice(group, s, gateway):
    from urllib.parse import quote
    pusher.notify_admin(f"New station waiting: {s['sid']}",
                        f"{group} · heard by {gateway} at {s['lat']:.4f}, {s['lon']:.4f}. Tap to approve or ignore it.",
                        url=f"/admin/stations#s={quote(s['id'])}")


# crew/field stations posted by gateways (T-Deck etc.); approved ones join the observations layer
crew = crew_mod.CrewStations(DATA / "crew.db", on_new_station=_new_station_notice)
obs_data.crew = crew
ADMIN_TOKEN = os.environ.get("FW_ADMIN_TOKEN", "")  # turns on /admin; unset = no admin page

health = health_mod.Health(DATA, notify=lambda title, body: pusher.notify_admin(title, body))
health.add("ECCC alerts", health_mod.alerts_check(wx_alerts))
health.add("CWFIS", health_mod.cwfis_check(cwfis, today))


def _first_area():
    doc = json.loads(AOI_FILE.read_text(encoding="utf-8"))
    items = doc["areas"]
    return next((a for a in items if a["id"] == doc.get("default")), items[0] if items else None)


health.add("Open-Meteo forecast", health_mod.weather_check(wxpoint, _first_area))
if os.environ.get("FW_FIRES", "1") != "0":
    health.add("Fire detections", health_mod.fires_check(fire_data))
if os.environ.get("FW_OBS", "1") != "0":
    health.add("Station observations", health_mod.obs_check(obs_data))
_stop = threading.Event()


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=wx_alerts.loop, args=(_stop,), name="alerts", daemon=True).start()
    threading.Thread(target=wxpoint.loop, args=(_stop, _aoi_list), name="openmeteo", daemon=True).start()
    if os.environ.get("FW_FIRES", "1") != "0":
        threading.Thread(target=fire_data.loop, args=(_stop,), name="fires", daemon=True).start()
    if os.environ.get("FW_RDPS", os.environ.get("FW_WIND", "1")) != "0":
        threading.Thread(target=rdps_maps.loop, args=(_stop,), name="rdps", daemon=True).start()
    if os.environ.get("FW_SMOKE", "1") != "0":
        threading.Thread(target=bluesky.loop, args=(_stop,), name="bluesky", daemon=True).start()
        threading.Thread(target=eer_plume.loop, args=(_stop,), name="eer", daemon=True).start()
        if eer_region:
            threading.Thread(target=eer_region.loop, args=(_stop,), name="eer_region", daemon=True).start()
    if os.environ.get("FW_RDPS", os.environ.get("FW_WIND", "1")) != "0":
        health.add("RDPS wind", health_mod.rdps_check(rdps_maps, rdps.run_time))
    if os.environ.get("FW_SMOKE", "1") != "0":
        health.add("EER smoke plume", health_mod.smoke_check(eer_plume))
        if eer_region:
            health.add("EER regional plume", health_mod.smoke_check(eer_region))
        health.add("BlueSky smoke", health_mod.smoke_check(bluesky, seasonal=True))
    if os.environ.get("FW_OBS", "1") != "0":
        threading.Thread(target=obs_data.loop, args=(_stop,), name="obs", daemon=True).start()
    if os.environ.get("FW_LIGHTNING", "1") != "0":
        threading.Thread(target=ltg.loop, args=(_stop,), name="lightning", daemon=True).start()
    if os.environ.get("FW_SNOWLOG", "1") != "0":
        threading.Thread(target=snow_log.loop, args=(_stop,), name="snowlog", daemon=True).start()
    if os.environ.get("FW_CFFDRSLOG", "1") != "0":
        threading.Thread(target=fire_log.loop, args=(_stop,), name="cffdrslog", daemon=True).start()
    if os.environ.get("FW_REPORT", "1") != "0":
        threading.Thread(target=weekly.loop, args=(_stop,), name="report", daemon=True).start()
    if os.environ.get("FW_HEALTH", "1") != "0":
        threading.Thread(target=health.loop, args=(_stop,), name="health", daemon=True).start()
    yield
    _stop.set()


app = FastAPI(title="CWFIS fire weather forecast", lifespan=lifespan)


def load_areas():
    # Re-read each time so edits to aois.json show up without a restart
    doc = json.loads(AOI_FILE.read_text(encoding="utf-8"))
    return doc.get("default"), doc["areas"]


def find_area(aoi_id):
    _, areas = load_areas()
    for a in areas:
        if a["id"] == aoi_id:
            return a
    raise HTTPException(404, f"unknown area {aoi_id!r}")


@app.get("/api/areas")
def areas():
    default, items = load_areas()
    return {"default": default, "areas": items}


@app.get("/api/layers")
async def layers():
    try:
        return {"wms": cwfis.WMS, "layers": await run_in_threadpool(cwfis.layers)}
    except Exception as e:
        log.warning("layer list failed: %s", e)
        raise HTTPException(502, "CWFIS isn't answering right now")


@app.get("/api/lightning")
def lightning_cells(minutes: int = Query(60, ge=10, le=1440),
                    bbox: str | None = Query(None, pattern=r"^-?[\d.]+,-?[\d.]+,-?[\d.]+,-?[\d.]+$")):
    """CLDN lightning, every 2.5 km cell with flashes in the last `minutes` (10-minute periods, up to 24 h):
    [lon, lat, flashes, minutes older than the newest period]. bbox=w,s,e,n limits it to the view."""
    b = tuple(float(v) for v in bbox.split(",")) if bbox else None
    return {**ltg.cells(minutes, b), "status": ltg.status(), "near_km": lightning.NEAR_KM}


@app.get("/api/lightning/area/{aoi}.csv")
def lightning_area_csv(aoi: str, days: int = Query(30, ge=1, le=3660)):
    """Every logged lightning cell inside or within NEAR_KM of the area's box over the last `days`."""
    find_area(aoi)
    t1 = datetime.now(timezone.utc)
    rows = ltg.log_rows(aoi, t1 - timedelta(days=days), t1)
    text = "period_end_utc,lon,lat,flashes,km_from_area\n" + "".join(f"{r['t']},{r['lon']},{r['lat']},{r['n']},{r['km']}\n" for r in rows)
    return Response(text, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="fwx-{aoi}-lightning-{days}d.csv"', "Cache-Control": "no-store"})


@app.get("/api/lightning/area/{aoi}")
def lightning_area(aoi: str, hours: int = Query(24, ge=1, le=24 * 400)):
    """Lightning logged inside and near an area: totals, nearest, last strike, and flashes per 10-minute period."""
    find_area(aoi)
    return ltg.area(aoi, hours)


@app.get("/api/goes")
async def goes_times():
    """GOES-East/West natural colour (GeoMet WMS) and each layer's current time range."""
    return {"wms": goes.WMS, "layers": await run_in_threadpool(goes.times)}


@app.get("/api/snow")
async def snow_layers():
    """GeoMet snow depth layers (CaLDAS analysis, HRDPS forecast) and their current time windows."""
    return {"wms": snowdepth.WMS, "layers": await run_in_threadpool(snowdepth.layers)}


def _period(start):
    last = cwfis.last_date()
    if last is None:
        raise HTTPException(502, "CWFIS isn't answering right now")
    first = date.fromisoformat(start) if start else today() - timedelta(days=1)
    if first > last:
        raise HTTPException(400, f"CWFIS has nothing after {last.isoformat()}")
    return first, min(last, first + timedelta(days=MAX_DAYS - 1))


@app.get("/api/forecast")
async def forecast(aoi: str, start: str | None = Query(None, pattern=r"^\d{4}-\d\d-\d\d$")):
    area = find_area(aoi)
    first, last = await run_in_threadpool(_period, start)
    rows = await run_in_threadpool(cwfis.area_daily, area, first, last)
    return {"area": area, "first": first.isoformat(), "last": last.isoformat(), "rows": rows}


@app.get("/api/forecast.pdf")
async def forecast_pdf(request: Request, aoi: str, start: str | None = Query(None, pattern=r"^\d{4}-\d\d-\d\d$")):
    area = find_area(aoi)
    usage_log.record(_ip(request), "main", "pdf", aoi=area["id"], ua=request.headers.get("user-agent"))
    first, last = await run_in_threadpool(_period, start)
    rows = await run_in_threadpool(cwfis.area_daily, area, first, last)
    if not rows:
        raise HTTPException(502, "CWFIS returned no values for this area")
    in_effect = (wx_alerts.for_area(area["id"]) or {}).get("alerts", [])
    pdf = await run_in_threadpool(report_pdf.build, area, rows, today(), datetime.now(TZ), in_effect)
    name = re.sub(r"[^A-Za-z0-9]+", "-", area["name"]).strip("-")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="fire-weather-{name}-{first.isoformat()}.pdf"'})


# ---- the area panel: point forecast, hourly fire weather, next three days' CWFIS FWI ------------------

def _area_panel(area):
    t = today()
    out = {"area": area, "today": t.isoformat(), "fwi_days": [], "weather": None, "errors": {},
           "fetched": datetime.now(TZ).isoformat(timespec="seconds"), "cwfis_last": None}
    rows = []
    try:
        first, last = _period((t - timedelta(days=1)).isoformat())
        rows = cwfis.area_daily(area, first, last)  # same days and cache as the default PDF
        out["fwi_days"] = [r for r in rows if t.isoformat() <= r["date"] <= (t + timedelta(days=2)).isoformat()]
        # daily codes for the Rx tab's prescription check, every day CWFIS has
        out["daily_codes"] = [{k: r.get(k) for k in ("date", "dmc", "dc", "bui")} for r in rows]
        have = [r["date"] for r in rows if r.get("fwi") is not None]
        out["cwfis_last"] = max(have) if have else None
    except Exception as e:
        log.warning("CWFIS for %s: %s", area["id"], e)
        out["errors"]["cwfis"] = "CWFIS isn't answering right now"
    out["smoke"] = smoke.area_outlook(area["id"], (eer_plume, bluesky))
    b = area.get("bbox")
    lat, lon = ((b[1] + b[3]) / 2, (b[0] + b[2]) / 2) if b else (area["lat"], area["lon"])
    out["obs"] = obs_data.near(lat, lon)
    try:
        out["weather"] = wxpoint.area_weather(area, rows)
    except Exception as e:
        log.warning("Open-Meteo for %s: %s", area["id"], e)
        out["errors"]["weather"] = "The weather forecast isn't available right now"
    return out


@app.get("/api/area/{aoi}")
async def area_panel(aoi: str):
    return await run_in_threadpool(_area_panel, find_area(aoi))


# ---- beta interface: base status (one statement, the items behind it, a 48 h timeline) ---------------------

def _status(area, force_season=None):
    panel = _area_panel(area)
    cur = wx_alerts.for_area(area["id"])
    alerts_area = _with_acks([cur])[0] if cur else None
    try:
        near = fire_data.near(area, 24)
    except Exception:
        near = None
    snow = _area_snow(area)
    return base_status.build(area, panel, alerts_area, near, (eer_plume, bluesky), snow=snow, force_season=force_season)


def _area_snow(area):
    try:
        return snowdepth.area_snow(area, obs_data.snow_near(*_area_centre(area)))
    except Exception as e:
        log.warning("snow cover for %s: %s", area["id"], e)
        return None


@app.get("/api/snow/area/{aoi}")
def snow_area(aoi: str):
    """Snow on the ground inside an area: CaLDAS, HRDPS and station snow depth, and the best estimate."""
    out = _area_snow(find_area(aoi))
    if out is None:
        raise HTTPException(502, "Neither CaLDAS nor HRDPS is answering")
    return out


@app.get("/api/status/{aoi}")
async def area_status(aoi: str, season: str | None = Query(None, pattern="^(winter|patchy|grass|growing)$")):
    """season= previews that seasonal mode (sample season text; the rest of the status is live)."""
    return await run_in_threadpool(_status, find_area(aoi), season)


# ---- RDPS frames for the map overlays: 10 m wind, precipitation rate and type ------------------------------

# ---- smoke forecasts: ECCC FireWork (GeoMet WMS) and BlueSky Canada (PNG frames from its netCDF) --------

@app.get("/api/smoke")
async def smoke_meta():
    return {"wms": smoke.WMS, "firework": await run_in_threadpool(smoke.firework), "bluesky": bluesky.meta(),
            "eer": eer_plume.meta(), "eer_region": eer_region.meta() if eer_region else None, "bins": smoke.PM_BINS}


@app.get("/api/smoke/bluesky/{run}/{i}.png")
def bluesky_frame(run: str, i: int):
    if not re.fullmatch(r"\d{12}", run):
        raise HTTPException(404)
    p = bluesky.path(run, i)
    if not p.exists():
        raise HTTPException(404, "no such hour")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "public, max-age=86400, immutable"})


@app.get("/api/smoke/area/{aoi}")
def smoke_area(aoi: str):
    """The smoke outlook for an area from the plume model and BlueSky: peak PM2.5, when, hours elevated."""
    return smoke.area_outlook(find_area(aoi)["id"], (eer_plume, bluesky))


@app.get("/api/smoke/eer/{run}/{i}.json")
def eer_frame(run: str, i: int, src: str = ""):
    if not re.fullmatch(r"\d{12}", run):
        raise HTTPException(404)
    plume = eer_region if src == "region" and eer_region else eer_plume
    p = plume.path(run, i)
    if not p.exists():
        raise HTTPException(404, "no such hour")
    return FileResponse(p, media_type="application/json", headers={"Cache-Control": "public, max-age=86400, immutable"})


@app.get("/api/rdps")
def rdps_meta():
    return rdps_maps.meta()


@app.get("/api/rdps/{run}/mslp/{fh}.json")
def rdps_mslp(run: str, fh: int):
    """Isobars and H/L centres for an RDPS hour (see rdps.mslp_features)."""
    if not re.fullmatch(r"\d{10}", run):
        raise HTTPException(404)
    p = rdps_maps.path(run, "mslp", fh)
    if not p.is_file():
        raise HTTPException(404, "no pressure for this hour")
    return FileResponse(p, media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/rdps/{run}/{var}/{fh}")
def rdps_frame(run: str, var: str, fh: int):
    if not re.fullmatch(r"\d{10}", run) or var not in rdps.SERVED:
        raise HTTPException(404)
    p = rdps_maps.path(run, var, fh)
    if not p.is_file():
        raise HTTPException(404, "no such frame (a newer run may have replaced it)")
    # stored gzipped; the browser inflates it
    return FileResponse(p, media_type="application/octet-stream",
                        headers={"Content-Encoding": "gzip", "Cache-Control": "public, max-age=31536000, immutable"})


# ---- ECCC alerts and push notifications ----------------------------------------------------------

ACK_LOG = DATA / "alert_acks.jsonl"  # every acknowledgement, append-only
_ack_lock = threading.Lock()


def _read_acks():
    try:
        lines = ACK_LOG.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _ts(s):
    """Seconds since the epoch for an ISO time (with Z or an offset); 0 if it can't be read."""
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d.timestamp() if d.tzinfo else d.replace(tzinfo=TZ).timestamp()
    except Exception:
        return 0


def _with_acks(areas):
    """Each active alert gets the latest acknowledgement made while it was in effect (key: area + alert name).

    An ack older than the alert's first appearance belongs to an earlier alert of the same name.
    """
    latest = {}
    for a in _read_acks():
        latest[(a["area"], a["name"])] = a
    out = []
    for v in areas:
        v = dict(v)
        al = []
        for x in v["alerts"]:
            x = dict(x)
            first = wx_alerts.first_seen.get(f"{v['id']}|{x['name']}")
            ack = latest.get((v["id"], x["name"]))
            if ack and first and _ts(ack["at"]) < _ts(first):
                ack = None
            x["first_seen"], x["ack"] = first, ack
            al.append(x)
        v["alerts"] = al
        out.append(v)
    return out


@app.get("/api/alerts")
def weather_alerts():
    return {"poll_min": alerts.POLL_MIN, "now": datetime.now().astimezone().isoformat(timespec="seconds"),
            "areas": _with_acks(wx_alerts.view())}


@app.post("/api/alerts/ack")
def ack_alert(area: str = Body(...), name: str = Body(...), by: str = Body(...), issued: str | None = Body(None)):
    by = re.sub(r"\s+", " ", by).strip()[:40]
    if not by:
        raise HTTPException(400, "enter your name or initials")
    cur = wx_alerts.for_area(area)
    if not cur or name not in {x["name"] for x in cur["alerts"]}:
        raise HTTPException(404, "that alert is no longer in effect")
    rec = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "area": area, "name": name,
           "issued": issued, "by": by}
    with _ack_lock:
        DATA.mkdir(parents=True, exist_ok=True)
        with ACK_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    log.warning("ALERT ACK %s: %s by %s", area, name, by)
    return rec


@app.get("/api/alerts/acklog")
def ack_log(area: str | None = None, limit: int = Query(20, ge=1, le=500)):
    rows = [a for a in _read_acks() if area is None or a["area"] == area]
    return {"acks": rows[-limit:][::-1]}


# ---- fire detections: FIRMS satellite hotspots and CWFIS agency-reported fires ----------------------------

@app.get("/api/fires")
def fire_map(bbox: str | None = Query(None, pattern=r"^-?[\d.]+,-?[\d.]+,-?[\d.]+,-?[\d.]+$"),
             hours: int = Query(24, ge=1, le=fires.KEEP_HOURS), hotspots: bool = True, reported: bool = True):
    """Satellite hotspots (last `hours`) and the agency-reported fires in effect now (not time-limited)."""
    box = tuple(float(v) for v in bbox.split(",")) if bbox else None
    return fire_data.geojson(box, hours, hotspots=hotspots, reported=reported)


@app.get("/api/obs")
def observations(bbox: str | None = Query(None, pattern=r"^-?[\d.]+,-?[\d.]+,-?[\d.]+,-?[\d.]+$"),
                 src: str | None = Query(None, pattern=r"^[A-Z,]{0,30}$")):
    """Latest reading at each station (ECCC, Manitoba and crew), optionally inside west,south,east,north and only
    the networks in src (any of ECCC,MB,CREW)."""
    box = tuple(float(x) for x in bbox.split(",")) if bbox else None
    srcs = [x for x in (src or "").split(",") if x in ("ECCC", "MB", "CREW")] or None
    return Response(json.dumps(obs_data.stations(box, srcs), separators=(",", ":")), media_type="application/json",
                    headers={"Cache-Control": "public, max-age=120"})


@app.get("/api/obs/history/{sid}")
def observation_history(sid: str):
    """The last 24 h of readings for a Manitoba or crew station (ECCC readings aren't kept)."""
    if not re.fullmatch(r"[a-z]+:[\w.:-]{1,90}", sid):
        raise HTTPException(404)
    return {"id": sid, "rows": obs_data.history(sid)}


@app.get("/api/fires/area/{aoi}")
def fires_near(aoi: str, hours: int = Query(24, ge=1, le=fires.KEEP_HOURS), km: float = Query(fires.NEAR_KM, ge=0, le=200)):
    return fire_data.near(find_area(aoi), hours, km)


@app.get("/api/push/key")
def push_key():
    return {"key": pusher.public_key}


@app.post("/api/push/subscribe")
def push_subscribe(subscription: dict = Body(...), areas: list[str] | str = Body(...)):
    if isinstance(areas, str) and areas != "all":
        raise HTTPException(400, 'areas must be a list of area ids or "all"')
    _, known = load_areas()
    ids = {a["id"] for a in known}
    if areas != "all" and not set(areas) <= ids:
        raise HTTPException(400, "unknown area")
    try:
        return pusher.subscribe(subscription, areas)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/push/status")
def push_status(endpoint: str = Body(..., embed=True)):
    return pusher.status(endpoint)


@app.post("/api/push/unsubscribe")
def push_unsubscribe(endpoint: str = Body(..., embed=True)):
    pusher.unsubscribe(endpoint)
    return {"subscribed": False, "areas": []}


@app.post("/api/push/test")
async def push_test(endpoint: str = Body(..., embed=True)):
    if not await run_in_threadpool(pusher.send_test, endpoint):
        raise HTTPException(400, "couldn't send to this browser; turn notifications off and on again")
    return {"sent": True}


# ---- usage beacons, the about page and the admin page ----------------------------------------------------

def _ip(request):
    return request.client.host if request.client else "?"


@app.post("/api/usage", status_code=204)
async def usage_beacon(request: Request):
    """{page, ev, aoi, base, layers} from the pages; sent with navigator.sendBeacon (text/plain JSON)."""
    try:
        b = json.loads((await request.body())[:4000] or b"{}")
    except ValueError:
        return Response(status_code=204)
    if isinstance(b, dict):
        ok = usage_log.record(_ip(request), b.get("page"), b.get("ev", "view"), aoi=b.get("aoi"), base=b.get("base"),
                              layers=b.get("layers"), ua=request.headers.get("user-agent"), sid=b.get("sid"),
                              secs=b.get("secs"), act=b.get("act"), vote=b.get("vote"), text=b.get("text"))
        if ok and b.get("ev") == "fb":  # feedback is rare and worth seeing right away
            where = f" ({b['aoi']})" if isinstance(b.get("aoi"), str) and re.fullmatch(r"[\w-]{1,40}", b["aoi"]) else ""
            text = re.sub(r"[\x00-\x1f\x7f]", " ", b["text"]) if isinstance(b.get("text"), str) else ""
            await run_in_threadpool(pusher.notify_admin, f"FWX feedback {'👍' if b['vote'] == 'up' else '👎'}{where}",
                                    text.strip()[:200] or "(no comment)")
    return Response(status_code=204)


def _admin(token):
    if not ADMIN_TOKEN or not token or not secrets.compare_digest(token, ADMIN_TOKEN):
        raise HTTPException(404)


@app.get("/api/admin/usage")
def admin_usage(days: int = Query(14, ge=1, le=120), exclude: str = "", x_admin_token: str = Header("")):
    _admin(x_admin_token)
    out = usage_log.summary(days, exclude={s.strip() for s in exclude.split(",") if s.strip()})
    _, known = load_areas()
    names = {a["id"]: a["name"] for a in known}
    for b in out["by_base"]:
        b["name"] = names.get(b["aoi"], b["aoi"])
    return out


@app.get("/api/admin/health")
def admin_health(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    return {"checks": health.report(), "admin_devices": pusher.admin_count()}


@app.post("/api/admin/health/run")
async def admin_health_run(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    await run_in_threadpool(health.run_once)
    return {"checks": health.report()}


@app.post("/api/admin/push/subscribe")
def admin_push_subscribe(subscription: dict = Body(...), label: str = Body(""), x_admin_token: str = Header("")):
    _admin(x_admin_token)
    try:
        return {"admin_devices": pusher.add_admin(subscription, label)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/admin/push/remove")
def admin_push_remove(endpoint: str = Body(..., embed=True), x_admin_token: str = Header("")):
    _admin(x_admin_token)
    return {"admin_devices": pusher.remove_admin(endpoint)}


@app.post("/api/admin/push/test")
async def admin_push_test(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    n = await run_in_threadpool(pusher.notify_admin, "FWX admin test", "Health notices will arrive like this.")
    return {"sent": n}


weekly = report_mod.Weekly(DATA, TZ, lambda: report_mod.build(usage_log, health.events(), log_tally, load_areas()[1]))


@app.get("/api/admin/report")
async def admin_report(x_admin_token: str = Header("")):
    """This week's report as it stands now (not published), and when the last one was sent."""
    _admin(x_admin_token)
    text = await run_in_threadpool(lambda: report_mod.build(usage_log, health.events(), log_tally, load_areas()[1]))
    return {"text": text, "last": weekly.last(), "repo": os.environ.get("FW_REPORT_REPO") or None}


@app.post("/api/admin/report/publish")
async def admin_report_publish(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    day, _, status = await run_in_threadpool(weekly.make)
    return {"day": day, "status": status}


# ---- crew stations: gateway ingest (key per gateway) and their admin ---------------------------------------

@app.post("/api/ingest")
async def ingest(request: Request, authorization: str = Header("")):
    """Readings from a field gateway. See stations.py for the format; the gateway's key goes in
    'Authorization: Bearer <key>'. Answers per reading: accepted, duplicate, out_of_range, too_old, ..."""
    raw = await request.body()
    if len(raw) > 512_000:
        raise HTTPException(413, "body over 512 kB; send smaller batches")
    try:
        gw = await run_in_threadpool(crew.gateway_for, authorization)  # check the key before reading the body
        body = json.loads(raw or b"{}")
        return await run_in_threadpool(crew.ingest, authorization, body, _ip(request))
    except crew_mod.Refused as e:
        raise HTTPException(e.status, str(e), headers={"WWW-Authenticate": "Bearer"} if e.status == 401 else None)
    except ValueError:
        raise HTTPException(400, "body must be JSON")


@app.get("/api/admin/crew")
def admin_crew(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    return crew.admin_view()


@app.post("/api/admin/crew/{action}")
def admin_crew_action(action: str, b: dict = Body(...), x_admin_token: str = Header("")):
    _admin(x_admin_token)
    try:
        if action == "group":
            return crew.add_group(b.get("name"))
        if action == "group-set":
            crew.set_group(b["id"], private=b.get("private"), name=b.get("name"))
        elif action == "gateway":
            return crew.add_gateway(b.get("group"), b.get("label"))
        elif action == "revoke":
            crew.revoke_gateway(b.get("id"))
        elif action == "station":
            crew.set_station(b["id"], status=b.get("status"), name=b.get("name"), private=b.get("private"))
        else:
            raise HTTPException(404)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


def _is_admin(token):
    return bool(ADMIN_TOKEN and token and secrets.compare_digest(token, ADMIN_TOKEN))


def _crew_ids(ids):
    out = [x.strip() for x in (ids or "").split(",") if x.strip()][:8]
    if not out or not all(re.fullmatch(r"(crew:)?[\w.-]{1,40}:[\w.-]{1,40}", x) for x in out):
        raise HTTPException(400, "ids: one to eight station ids, comma separated")
    return out


def _forecast_at(lat, lon, t0, t1):
    """The Open-Meteo GEM hourly forecast at a point over [t0, t1], times in UTC, for comparing with observations.
    Open-Meteo keeps yesterday plus 7 days, so older ranges get nothing."""
    try:
        om, fetched, problem = wxpoint.point(round(lat, 2), round(lon, 2))
    except Exception as e:
        return {"error": str(e)[:120]}
    off = timedelta(seconds=om.get("utc_offset_seconds", 0))
    h = om["hourly"]
    keep = {"t": [], "temp": [], "rh": [], "ws": [], "gust": [], "wd": []}
    for i, lt in enumerate(h["time"]):
        t = (datetime.fromisoformat(lt) - off).replace(tzinfo=timezone.utc)
        if t0 <= t <= t1:
            keep["t"].append(crew_mod._iso(t))
            for k, src in (("temp", "temperature_2m"), ("rh", "relative_humidity_2m"), ("ws", "wind_speed_10m"),
                           ("gust", "wind_gusts_10m"), ("wd", "wind_direction_10m")):
                keep[k].append(h[src][i])
    return keep | {"model": "ECCC GEM via Open-Meteo", "stale": problem is not None,
                   "fetched": crew_mod._iso(datetime.fromtimestamp(fetched, timezone.utc))}


@app.get("/api/crew/history")
def crew_history(ids: str, frm: str | None = Query(None, alias="from"), to: str | None = None,
                 forecast: bool = True, x_admin_token: str = Header("")):
    """Readings of 1-8 crew stations over a range (default the last 24 h, at most 31 days), thinned into buckets
    when there are too many for a chart. With one station, also the forecast at its position for the same hours.
    Approved, public stations only, unless the admin key is sent."""
    admin = _is_admin(x_admin_token)
    try:
        t0, t1 = crew_mod.parse_range(frm, to)
    except ValueError as e:
        raise HTTPException(400, str(e))
    stations = [h for h in (crew.history_range(i, t0, t1, admin) for i in _crew_ids(ids)) if h]
    if not stations:
        raise HTTPException(404, "no such station, or it isn't public")
    out = {"from": crew_mod._iso(t0), "to": crew_mod._iso(t1), "stations": stations}
    s = stations[0]
    if forecast and len(stations) == 1 and s["lat"] is not None:
        out["forecast"] = _forecast_at(s["lat"], s["lon"], t0, t1)
    return out


@app.get("/api/crew/stations")
def crew_station_list():
    """Approved public crew stations with a reading in the last few hours (for the history page's compare picker)."""
    return {"stations": [{k: x[k] for k in ("id", "name", "owner", "lat", "lon", "t")} for x in crew.latest()]}


@app.get("/api/crew/history.csv")
def crew_history_csv(ids: str, frm: str | None = Query(None, alias="from"), to: str | None = None,
                     x_admin_token: str = Header("")):
    """Every reading (not thinned) of 1-8 crew stations over the range, as CSV."""
    try:
        t0, t1 = crew_mod.parse_range(frm, to)
    except ValueError as e:
        raise HTTPException(400, str(e))
    text, n = crew.history_csv(_crew_ids(ids), t0, t1, _is_admin(x_admin_token))
    name = f"fwx-stations-{t0:%Y%m%d-%H%M}-{t1:%Y%m%d-%H%M}.csv"
    return Response(text, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Rows": str(n), "Cache-Control": "no-store"})


# ---- season review: logged snow on the ground and CWFIS daily obs, per area and season (1 Aug - 31 Jul) ------

def _season(season):
    y = season if season is not None else snowdepth.season_of(today())
    d0, d1 = snowdepth.season_range(y)
    return y, d0, min(d1, today())


def _seasons():
    ys = set(snow_log.seasons()) | {snowdepth.season_of(today())}
    for c in fire_log.coverage().values():
        if c["first"]:
            ys |= set(range(snowdepth.season_of(date.fromisoformat(c["first"])),
                            snowdepth.season_of(date.fromisoformat(c["last"])) + 1))
    return sorted(ys, reverse=True)


def _ltg_summary(days):
    return {"days_inside": sum(1 for d in days if d[1]), "days_near": len(days), "inside": sum(d[1] for d in days),
            "near": sum(d[2] for d in days), "last": days[-1][0] if days else None,
            "last_inside": next((d[0] for d in reversed(days) if d[1]), None)}


@app.get("/api/review")
def review(season: int | None = Query(None, ge=2000, le=2100)):
    """Every area's snow and fire-weather numbers for a season, plus each one's daily snow (best estimate)
    and FWI for the overview sparklines."""
    y, d0, d1 = _season(season)
    areas = _aoi_list()
    ids = [a["id"] for a in areas]
    snow, fire = snow_log.daily(ids, d0, d1), fire_log.daily(ids, d0, d1)
    bolts = ltg.daily(ids, d0, d1)
    out = []
    for a in areas:
        best = snowdepth.best_daily(snow[a["id"]])
        out.append({"id": a["id"], "name": a["name"], "prov": a.get("prov"),
                    "snow": snowdepth.summarize(best, d0, d1), "fire": cffdrs_log.summarize(fire[a["id"]]),
                    "lightning": _ltg_summary(bolts[a["id"]]),
                    "spark": {"snow": [[r[0], r[1]] for r in best], "fwi": [[r["date"], r["fwi"]] for r in fire[a["id"]]]}})
    return {"season": y, "seasons": _seasons(), "from": d0.isoformat(), "to": d1.isoformat(), "areas": out,
            "covered_day_pct": snowdepth.COVERED_DAY_PCT, "near_km": lightning.NEAR_KM, "cover_cm": snowdepth.COVER_CM,
            "logging": {"snow": snow_log.last, "cffdrs": fire_log.state, "cffdrs_coverage": fire_log.coverage()}}


@app.get("/api/review/{aoi}.csv")
def review_area_csv(aoi: str, season: int | None = Query(None, ge=2000, le=2100)):
    """One row per day of the season: snow (best estimate and each source) and the CWFIS obs."""
    import csv, io
    area = find_area(aoi)
    y, d0, d1 = _season(season)
    snow = snow_log.daily([aoi], d0, d1)[aoi]
    fire = {r["date"]: r for r in fire_log.daily([aoi], d0, d1)[aoi]}
    best = {r[0]: r for r in snowdepth.best_daily(snow)}
    src = {k: {r[0]: r for r in v} for k, v in snow.items()}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "snow_mean_cm", "snow_max_cm", "snow_covered_pct", "snow_source",
                "hrdps_mean_cm", "caldas_mean_cm", "stations_median_cm", *cffdrs_log.COLS])
    d = d0
    while d <= d1:
        k = d.isoformat()
        b, f = best.get(k), fire.get(k)
        sv = lambda s: (src.get(s, {}).get(k) or [None, None])[1]
        if b or f or any(src.get(s, {}).get(k) for s in ("stations",)):
            w.writerow([k, *(b[1:5] if b else [None] * 4), sv("hrdps"), sv("caldas"), sv("stations"),
                        *[(f or {}).get(c) for c in cffdrs_log.COLS]])
        d += timedelta(days=1)
    name = f"fwx-{aoi}-season-{y}-{str(y + 1)[2:]}.csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.get("/api/review/{aoi}")
def review_area(aoi: str, season: int | None = Query(None, ge=2000, le=2100)):
    """One area's season, day by day: snow from each source and the best estimate, and the CWFIS obs."""
    area = find_area(aoi)
    y, d0, d1 = _season(season)
    snow = snow_log.daily([aoi], d0, d1)[aoi]
    fire = fire_log.daily([aoi], d0, d1)[aoi]
    best = snowdepth.best_daily(snow)
    bolts = ltg.daily([aoi], d0, d1)[aoi]
    return {"id": aoi, "lightning": bolts, "lightning_summary": _ltg_summary(bolts), "near_km": lightning.NEAR_KM, "name": area["name"], "season": y, "from": d0.isoformat(), "to": d1.isoformat(),
            "snow": snow, "best": best, "fire": fire,
            "snow_summary": snowdepth.summarize(best, d0, d1), "fire_summary": cffdrs_log.summarize(fire)}


@app.get("/review")
def review_page():
    return FileResponse(ROOT / "static" / "review.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/station")
def station_page():
    return FileResponse(ROOT / "static" / "station.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/admin/stations")
def admin_stations_page():
    if not ADMIN_TOKEN:
        raise HTTPException(404)
    return FileResponse(ROOT / "static" / "stations.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex"})


@app.get("/admin")
def admin_page():
    if not ADMIN_TOKEN:
        raise HTTPException(404)
    return Response(_ADMIN, media_type="text/html", headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex"})


@app.get("/about")
def about_page():
    return Response(_ABOUT, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    # served from the root so it can handle notifications for the whole site
    return FileResponse(ROOT / "static" / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(ROOT / "static" / "manifest.webmanifest", media_type="application/manifest+json")


def _versioned_index(page="index.html"):
    """index.html with ?v=<content hash> on its own scripts and stylesheet.

    Browsers (installed phone apps especially) cache /static files for a while and could run an old panel.js
    under a new index.html. A new hash after every deploy makes them fetch the new files.
    """
    html = (ROOT / "static" / page).read_text(encoding="utf-8")

    def ver(m):
        f = ROOT / "static" / m[2]
        if not f.is_file():
            return m[0]
        return f'{m[1]}/static/{m[2]}?v={hashlib.sha1(f.read_bytes()).hexdigest()[:10]}"'
    return re.sub(r'((?:src|href)=")/static/([\w.-]+\.(?:js|css))"', ver, html)


_INDEX = _versioned_index()


@app.get("/")
def index():
    return Response(_INDEX, media_type="text/html", headers={"Cache-Control": "no-cache"})


_RANGE = _versioned_index("range.html")
_ADMIN = _versioned_index("admin.html")


def _about():
    who = html.escape(os.environ.get("FW_ABOUT_CONTACT", "Rob, RTA Sustainability Officer, CFB Shilo"))
    mail = os.environ.get("FW_ABOUT_EMAIL", "")
    if re.fullmatch(r"[^@\s<>\"]+@[^@\s<>\"]+", mail):
        who += f' · <a href="mailto:{html.escape(mail)}">{html.escape(mail)}</a>'
    return _versioned_index("about.html").replace("{{CONTACT}}", who)


_ABOUT = _about()


_BETA = _versioned_index("beta.html")


@app.get("/beta")
@app.get("/beta/")
def beta_page():
    """Test interface, message first (see the interface review). Served at fwx-beta.rtams.ca too."""
    return Response(_BETA, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/range")
def range_panel():
    """Wall display for range control and the fire hall: ECCC alerts with acknowledgement, next 12 h wind."""
    return Response(_RANGE, media_type="text/html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

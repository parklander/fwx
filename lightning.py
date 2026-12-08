"""Lightning from ECCC's Canadian Lightning Detection Network (CLDN), as numbers, not map images.

Source: the MSC Datamart GeoTIFFs, {YYYYMMDD}T{HHmm}Z_MSC_Lightning_2.5km.tif, one every 10 minutes, 24 hours
kept (https://dd.weather.gc.ca/today/lightning/). Each holds flash density (cloud-to-ground and in-cloud) on a
2.5 km grid in flashes per km² per minute over the 10 minutes, masked beyond about 250 km of Canada. ECCC
normalises each cell by its exact area, so flashes ≈ density x cell area x 10 min. ECCC doesn't document the
grid's projection, so rasterio reads it from the file.

The server polls the Datamart, keeps every cell with lightning for the last 24 hours in memory (the map layer),
and logs, for good, every cell within NEAR_KM of an area's box (data/lightning.db), so a base keeps its lightning
history for holdover-fire checks and season review. New lightning inside or near an area can push a notification.
Product page: https://eccc-msc.github.io/open-data/msc-data/lightning/readme_lightning_en/
Data Source: Environment and Climate Change Canada.
"""
import io
import logging
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

log = logging.getLogger("lightning")

DIRS = ["https://dd.weather.gc.ca/today/lightning/", "https://dd.weather.gc.ca/{ymd}/WXO-DD/lightning/"]
NAME = re.compile(r"(\d{8}T\d{4})Z_MSC_Lightning_2\.5km\.tif")
PERIOD_MIN = 10
KEEP_H = 24
POLL_S = 120
NEAR_KM = float(os.environ.get("FW_LTG_NEAR_KM", "25"))  # logged and alerted out to this far from an area's box
PUSH_GAP_H = 1.0  # at most one lightning notification per area per this many hours
_session = requests.Session()


def _t(stamp):
    return datetime.strptime(stamp, "%Y%m%dT%H%M").replace(tzinfo=timezone.utc)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def decode(content):
    """GeoTIFF bytes -> (lon, lat, flashes, density) for cells with lightning (numpy arrays)."""
    import rasterio
    from rasterio.transform import xy
    from rasterio.warp import transform as warp
    with rasterio.MemoryFile(content) as mf, mf.open() as ds:
        a = ds.read(1, masked=True).astype(np.float64)
        crs, tf = ds.crs, ds.transform
    a = np.ma.filled(a, 0.0)
    a[~np.isfinite(a)] = 0.0
    rows, cols = np.nonzero(a > 0)
    if not rows.size:
        e = np.zeros(0)
        return e, e, e.astype(int), e
    dens = a[rows, cols]
    xs, ys = xy(tf, rows, cols)
    xs, ys = np.asarray(xs, float), np.asarray(ys, float)
    if crs and not crs.is_geographic:
        lon, lat = (np.asarray(v) for v in warp(crs, "EPSG:4326", xs, ys))
        unit = crs.linear_units_factor[1] if crs.linear_units_factor else 1.0
        area = np.full(rows.size, abs(tf.a * tf.e) * unit * unit / 1e6)
    else:
        lon, lat = xs, ys
        area = np.abs(tf.a * tf.e) * 111.32 ** 2 * np.cos(np.radians(lat))
    n = np.maximum(1, np.rint(dens * area * PERIOD_MIN)).astype(int)
    return lon, lat, n, dens


def _km(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def _box(area):
    b = area.get("bbox")
    return (b[0], b[1], b[2], b[3]) if b else (area["lon"], area["lat"], area["lon"], area["lat"])


def km_to_box(lat, lon, area):
    """Distance (km) from a point to an area's box; 0 inside."""
    w, s, e, n = _box(area)
    return _km(lat, lon, min(max(lat, s), n), min(max(lon, w), e))


class Lightning:
    def __init__(self, db_path, areas_fn, on_near=None):
        self.db_path, self.areas_fn, self.on_near = str(db_path), areas_fn, on_near
        self.lock = threading.Lock()
        self.frames = {}  # period end (datetime) -> (lon, lat, n)
        self.last_poll, self.last_error = None, None
        self._pushed = {}
        from pathlib import Path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS near (area TEXT NOT NULL, t TEXT NOT NULL, lon REAL NOT NULL,
                          lat REAL NOT NULL, n INTEGER NOT NULL, km REAL NOT NULL, PRIMARY KEY (area, t, lon, lat))""")
            db.execute("CREATE TABLE IF NOT EXISTS frames (t TEXT PRIMARY KEY, cells INTEGER, flashes INTEGER)")

    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    # ---- ingest ----
    def _listing(self):
        now = datetime.now(timezone.utc)
        names = set()
        for d in [DIRS[0]] + [DIRS[1].format(ymd=(now - timedelta(days=k)).strftime("%Y%m%d")) for k in (0, 1)]:
            try:
                r = _session.get(d, timeout=30)
                if r.ok:
                    names |= {(m[1], d) for m in NAME.finditer(r.text)}
            except Exception as e:
                self.last_error = f"listing {d}: {e}"
        best = {}
        for stamp, d in names:
            best.setdefault(stamp, d)
        return sorted(best.items())

    def poll(self, first=False):
        """Fetch any new files from the last KEEP_H hours. Returns the number of new frames."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=KEEP_H)
        with self.lock:
            have = set(self.frames)
        with self._db() as db:
            logged = {r[0] for r in db.execute("SELECT t FROM frames WHERE t >= ?", (_iso(cutoff),))}
        new = 0
        for stamp, d in self._listing():
            t = _t(stamp)
            if t < cutoff or t in have:
                continue
            try:
                r = _session.get(d + f"{stamp}Z_MSC_Lightning_2.5km.tif", timeout=60)
                r.raise_for_status()
                lon, lat, n, _ = decode(r.content)
            except Exception as e:
                self.last_error = f"{stamp}: {str(e)[:150]}"
                log.warning("lightning %s: %s", stamp, e)
                continue
            with self.lock:
                self.frames[t] = (lon, lat, n)
            if _iso(t) not in logged:
                self._log(t, lon, lat, n, alert=not first)
            new += 1
        with self.lock:
            for t in [t for t in self.frames if t < cutoff]:
                del self.frames[t]
        self.last_poll = _iso(datetime.now(timezone.utc))
        if new:
            self.last_error = None
        return new

    def _log(self, t, lon, lat, n, alert=True):
        rows, hits = [], {}
        areas = self.areas_fn()
        if lon.size:
            for area in areas:
                w, s, e, nn = _box(area)
                pad_lat = NEAR_KM / 111.0
                pad_lon = NEAR_KM / (111.0 * max(0.2, math.cos(math.radians((s + nn) / 2))))
                idx = np.nonzero((lon >= w - pad_lon) & (lon <= e + pad_lon) & (lat >= s - pad_lat) & (lat <= nn + pad_lat))[0]
                for i in idx:
                    km = km_to_box(lat[i], lon[i], area)
                    if km <= NEAR_KM:
                        rows.append((area["id"], _iso(t), round(float(lon[i]), 4), round(float(lat[i]), 4), int(n[i]), round(km, 1)))
                        h = hits.setdefault(area["id"], {"area": area, "flashes": 0, "inside": 0, "nearest_km": km})
                        h["flashes"] += int(n[i])
                        h["inside"] += int(n[i]) if km == 0 else 0
                        h["nearest_km"] = min(h["nearest_km"], km)
        with self.lock, self._db() as db:
            db.executemany("INSERT OR IGNORE INTO near VALUES (?,?,?,?,?,?)", rows)
            db.execute("INSERT OR REPLACE INTO frames VALUES (?,?,?)", (_iso(t), int(lon.size), int(n.sum()) if n.size else 0))
        if alert and self.on_near and t > datetime.now(timezone.utc) - timedelta(minutes=40):
            for aid, h in hits.items():
                last = self._pushed.get(aid)
                if last and time.time() - last < PUSH_GAP_H * 3600:
                    continue
                self._pushed[aid] = time.time()
                try:
                    self.on_near(h["area"], t, h)
                except Exception as e:
                    log.warning("lightning notify %s: %s", aid, e)

    def loop(self, stop):
        first = True
        while not stop.is_set():
            try:
                self.poll(first=first)
                first = False
            except Exception as e:
                self.last_error = str(e)[:200]
                log.warning("lightning poll failed: %s", e)
            stop.wait(POLL_S)

    # ---- views ----
    def latest(self):
        with self.lock:
            return max(self.frames) if self.frames else None

    def cells(self, minutes=60, bbox=None):
        """Cells with lightning in the last `minutes` (from the newest period), newest last:
        {"periods": [iso...], "latest", "cells": [[lon, lat, flashes, minutes_old], ...], "flashes"}.
        minutes_old is from the end of the newest period to the end of the cell's period."""
        with self.lock:
            frames = dict(self.frames)
        if not frames:
            return {"periods": [], "latest": None, "cells": [], "flashes": 0}
        end = max(frames)
        sel = sorted(t for t in frames if t > end - timedelta(minutes=minutes))
        out = []
        for t in sel:
            lon, lat, n = frames[t]
            m = np.ones(lon.size, bool)
            if bbox:
                w, s, e, nn = bbox
                m = (lon >= w) & (lon <= e) & (lat >= s) & (lat <= nn)
            age = int((end - t).total_seconds() // 60)
            out += [[round(float(a), 4), round(float(b), 4), int(c), age] for a, b, c in zip(lon[m], lat[m], n[m])]
        return {"periods": [_iso(t) for t in sel], "latest": _iso(end), "period_min": PERIOD_MIN, "cells": out,
                "flashes": sum(c[2] for c in out)}

    def area(self, area_id, hours=24):
        """An area's logged lightning (inside its box and within NEAR_KM): totals, the last strike, and each
        period's flashes, from the permanent log."""
        since = _iso(datetime.now(timezone.utc) - timedelta(hours=hours))
        with self._db() as db:
            per = [dict(r) for r in db.execute(
                "SELECT t, SUM(n) flashes, SUM(CASE WHEN km=0 THEN n ELSE 0 END) inside, MIN(km) nearest_km, COUNT(*) cells "
                "FROM near WHERE area=? AND t>=? GROUP BY t ORDER BY t", (area_id, since))]
            last = db.execute("SELECT t, km FROM near WHERE area=? ORDER BY t DESC, km LIMIT 1", (area_id,)).fetchone()
            last_in = db.execute("SELECT MAX(t) FROM near WHERE area=? AND km=0", (area_id,)).fetchone()[0]
        return {"area": area_id, "hours": hours, "near_km": NEAR_KM, "periods": per,
                "flashes": sum(p["flashes"] for p in per), "inside": sum(p["inside"] for p in per),
                "nearest_km": min((p["nearest_km"] for p in per), default=None),
                "last": dict(last) if last else None, "last_inside": last_in, "latest_period": _iso(self.latest()) if self.latest() else None}

    def log_rows(self, area_id, t0, t1):
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT t, lon, lat, n, km FROM near WHERE area=? AND t>=? AND t<? ORDER BY t",
                                                (area_id, _iso(t0), _iso(t1)))]

    def daily(self, area_ids, d0, d1):
        """{area: [[date, flashes_inside, flashes_near]]} (UTC days)."""
        q = ",".join("?" * len(area_ids))
        out = {a: [] for a in area_ids}
        with self._db() as db:
            for r in db.execute(f"SELECT area, substr(t,1,10) d, SUM(CASE WHEN km=0 THEN n ELSE 0 END) i, SUM(n) a FROM near "
                                f"WHERE area IN ({q}) AND t>=? AND t<? GROUP BY area, d ORDER BY d",
                                (*area_ids, f"{d0}T00:00:00Z", f"{d1 + timedelta(days=1)}T00:00:00Z")):
                out[r["area"]].append([r["d"], r["i"], r["a"]])
        return out

    def status(self):
        with self.lock:
            k = len(self.frames)
        latest = self.latest()
        return {"frames": k, "latest": _iso(latest) if latest else None, "last_poll": self.last_poll, "error": self.last_error}

"""Crew weather stations: readings posted by field gateways (e.g. a T-Deck relaying LoRa from T-Beam/Ecowitt stations).

Trust model
- A *group* (a crew, a base) owns *gateways* and *stations*.
- Each gateway has its own API key. Only a hash of the key is stored; the key is shown once when it's made.
  A gateway may post for any station of its own group and no other. Revoking a gateway kills only its key.
- A station id the group hasn't seen before is held as *pending*: its readings are kept but not public until an
  admin approves it (or ignores it, after which its readings are refused).
- Readings are checked: physical ranges, a timestamp no more than MAX_AGE_H old or MAX_AHEAD_S ahead, one reading
  per station per timestamp (a resend is a harmless duplicate), and at most one request per MIN_GAP_S per gateway.
- Public readers see approved stations of non-private groups, marked provisional.

Posting
    POST /api/ingest
    Authorization: Bearer fwx_gw_...
    {"gateway": "tdeck-01",            (optional, informational; the key decides which gateway it is)
     "readings": [{"station": "wx-a3f2", "t": "2026-12-01T20:31:00Z", "lat": 49.79, "lon": -99.63,
                   "temp": -2.1, "rh": 71, "ws": 12.4, "gust": 18.0, "wd": 290, "rain1h": 0.0,
                   "pres": 965.2, "batt": 3.9}, ...]}
Units: °C, %, km/h, degrees true, mm in the last hour, hPa, battery volts. Only station and t are required;
lat/lon may be left out for a station that already has a position. Unknown fields are ignored.
"""
import hashlib
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("fwx.stations")

MAX_BATCH = 500
MAX_AGE_H = 24          # LoRa/field buffering can hold readings back; older than this is refused
MAX_AHEAD_S = 300       # clock slop
MIN_GAP_S = 2           # per gateway between requests
KEEP_DAYS = 30
PUBLIC_KEEP_H = 3       # the map shows a station's latest reading for this long (like the other networks)
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
RANGES = {"temp": (-60, 60), "rh": (0, 100), "ws": (0, 250), "gust": (0, 300), "wd": (0, 360),
          "rain1h": (0, 300), "pres": (500, 1100), "batt": (0, 30)}
FIELDS = list(RANGES)


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def _iso(d):
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30]
    return s or "group"


MAX_RANGE_D = 31
MAX_POINTS = 800                       # per station, before thinning into buckets
BUCKETS_MIN = (5, 10, 15, 30, 60, 120)


def parse_range(frm, to):
    """(from, to) as aware UTC datetimes; defaults to the last 24 h; at most MAX_RANGE_D days."""
    def p(x):
        d = datetime.fromisoformat(x.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    t1 = p(to) if to else _now()
    t0 = p(frm) if frm else t1 - timedelta(hours=24)
    if t0 >= t1:
        raise ValueError("'from' must be before 'to'")
    if t1 - t0 > timedelta(days=MAX_RANGE_D):
        raise ValueError(f"at most {MAX_RANGE_D} days at a time")
    return t0, t1


def _bucket(rows, minutes):
    """Thin rows into fixed buckets: mean temp/RH/wind, lowest RH, highest gust and rain, vector-mean direction."""
    out, cur, key = [], [], None
    step = minutes * 60

    def flush():
        if not cur:
            return
        avg = lambda k: (lambda v: round(sum(v) / len(v), 2) if v else None)([r[k] for r in cur if r[k] is not None])
        mx = lambda k: (lambda v: max(v) if v else None)([r[k] for r in cur if r[k] is not None])
        mn = lambda k: (lambda v: min(v) if v else None)([r[k] for r in cur if r[k] is not None])
        u = [(r["ws"] or 0) * math.sin(math.radians(r["wd"])) for r in cur if r["wd"] is not None]
        v = [(r["ws"] or 0) * math.cos(math.radians(r["wd"])) for r in cur if r["wd"] is not None]
        wd = round(math.degrees(math.atan2(sum(u), sum(v))) % 360) if u and (any(u) or any(v)) else None
        last = cur[-1]
        out.append({"t": _iso(datetime.fromtimestamp(key * step, timezone.utc)), "n": len(cur),
                    "temp": avg("temp"), "rh": avg("rh"), "rh_min": mn("rh"), "ws": avg("ws"),
                    "gust": mx("gust") if mx("gust") is not None else mx("ws"), "wd": wd, "rain1h": mx("rain1h"),
                    "pres": avg("pres"), "batt": last["batt"], "lat": last["lat"], "lon": last["lon"]})

    for r in rows:
        k = int(datetime.fromisoformat(r["t"].replace("Z", "+00:00")).timestamp() // step)
        if k != key:
            flush()
            cur, key = [], k
        cur.append(r)
    flush()
    return out


class Refused(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


class CrewStations:
    def __init__(self, db_path, on_new_station=None):
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.on_new_station = on_new_station  # fn(group_name, station_row, gateway_label)
        self._last_post = {}
        self._pruned = 0.0
        with self.lock:
            self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS groups (id TEXT PRIMARY KEY, name TEXT NOT NULL, private INTEGER DEFAULT 0, created TEXT);
            CREATE TABLE IF NOT EXISTS gateways (id TEXT PRIMARY KEY, grp TEXT NOT NULL, label TEXT, key_hash TEXT UNIQUE,
                created TEXT, revoked TEXT, last_seen TEXT, last_ip TEXT, posts INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS stations (id TEXT PRIMARY KEY, grp TEXT NOT NULL, sid TEXT NOT NULL,
                name TEXT, status TEXT DEFAULT 'pending', private INTEGER DEFAULT 0, first_seen TEXT, last_seen TEXT,
                gateway TEXT, lat REAL, lon REAL);
            CREATE TABLE IF NOT EXISTS readings (station TEXT, t TEXT, gateway TEXT, lat REAL, lon REAL,
                temp REAL, rh REAL, ws REAL, gust REAL, wd REAL, rain1h REAL, pres REAL, batt REAL, received TEXT,
                PRIMARY KEY (station, t));
            CREATE INDEX IF NOT EXISTS readings_t ON readings (t);
            """)

    def _q(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # ---- admin --------------------------------------------------------------------------------------------
    def add_group(self, name):
        name = (name or "").strip()[:60]
        if not name:
            raise ValueError("a group needs a name")
        gid, n = slug(name), 1
        with self.lock:
            while self._q("SELECT 1 FROM groups WHERE id=?", (gid,)):
                n += 1
                gid = f"{slug(name)}-{n}"
            self.db.execute("INSERT INTO groups (id, name, created) VALUES (?,?,?)", (gid, name, _iso(_now())))
        return {"id": gid, "name": name}

    def add_gateway(self, grp, label):
        label = (label or "").strip()[:40] or "gateway"
        with self.lock:
            if not self._q("SELECT 1 FROM groups WHERE id=?", (grp,)):
                raise ValueError("no such group")
            key = "fwx_gw_" + secrets.token_urlsafe(32)
            gw = "gw-" + secrets.token_hex(4)
            self.db.execute("INSERT INTO gateways (id, grp, label, key_hash, created) VALUES (?,?,?,?,?)",
                            (gw, grp, label, _hash(key), _iso(_now())))
        return {"id": gw, "group": grp, "label": label, "key": key}  # the only time the key is ever returned

    def revoke_gateway(self, gw):
        with self.lock:
            cur = self.db.execute("UPDATE gateways SET revoked=? WHERE id=? AND revoked IS NULL", (_iso(_now()), gw))
        if not cur.rowcount:
            raise ValueError("no such active gateway")

    def set_group(self, grp, private=None, name=None):
        with self.lock:
            if private is not None:
                self.db.execute("UPDATE groups SET private=? WHERE id=?", (1 if private else 0, grp))
            if name:
                self.db.execute("UPDATE groups SET name=? WHERE id=?", (name.strip()[:60], grp))

    def set_station(self, st_id, status=None, name=None, private=None):
        if status is not None and status not in ("pending", "approved", "ignored"):
            raise ValueError("bad status")
        with self.lock:
            if not self._q("SELECT 1 FROM stations WHERE id=?", (st_id,)):
                raise ValueError("no such station")
            if status is not None:
                self.db.execute("UPDATE stations SET status=? WHERE id=?", (status, st_id))
            if name is not None:
                self.db.execute("UPDATE stations SET name=? WHERE id=?", (name.strip()[:60] or None, st_id))
            if private is not None:
                self.db.execute("UPDATE stations SET private=? WHERE id=?", (1 if private else 0, st_id))

    def admin_view(self):
        with self.lock:
            groups = self._q("SELECT id, name, private, created FROM groups ORDER BY name")
            gws = self._q("SELECT id, grp, label, created, revoked, last_seen, last_ip, posts FROM gateways ORDER BY created")
            sts = self._q("SELECT * FROM stations ORDER BY status='pending' DESC, last_seen DESC")
            for s in sts:
                r = self._q("SELECT * FROM readings WHERE station=? ORDER BY t DESC LIMIT 1", (s["id"],))
                s["latest"] = r[0] if r else None
                s["n24"] = self._q("SELECT COUNT(*) n FROM readings WHERE station=? AND t>=?",
                                   (s["id"], _iso(_now() - timedelta(hours=24))))[0]["n"]
        return {"groups": groups, "gateways": gws, "stations": sts}

    # ---- ingest -------------------------------------------------------------------------------------------
    def gateway_for(self, auth_header):
        m = re.match(r"^\s*Bearer\s+(\S+)\s*$", auth_header or "")
        if not m:
            raise Refused(401, "missing 'Authorization: Bearer <key>'")
        with self.lock:
            rows = self._q("SELECT g.*, gr.name AS group_name FROM gateways g JOIN groups gr ON gr.id=g.grp "
                           "WHERE key_hash=?", (_hash(m.group(1)),))
        if not rows or rows[0]["revoked"]:
            raise Refused(401, "unknown or revoked key")
        return rows[0]

    def ingest(self, auth_header, body, ip=None):
        gw = self.gateway_for(auth_header)
        t0 = time.monotonic()
        if t0 - self._last_post.get(gw["id"], -1e9) < MIN_GAP_S:
            raise Refused(429, f"at most one request per {MIN_GAP_S} s per gateway; batch readings instead")
        self._last_post[gw["id"]] = t0
        readings = body.get("readings") if isinstance(body, dict) else None
        if not isinstance(readings, list) or not readings:
            raise Refused(400, "body needs a non-empty 'readings' list")
        if len(readings) > MAX_BATCH:
            raise Refused(413, f"at most {MAX_BATCH} readings per request")
        now = _now()
        lo, hi = now - timedelta(hours=MAX_AGE_H), now + timedelta(seconds=MAX_AHEAD_S)
        results, new_stations, counts = [], [], {}
        with self.lock:
            for i, r in enumerate(readings):
                res = self._one(gw, r, now, lo, hi, new_stations)
                results.append({"i": i, "station": r.get("station") if isinstance(r, dict) else None, **res})
                counts[res["result"]] = counts.get(res["result"], 0) + 1
            self.db.execute("UPDATE gateways SET last_seen=?, last_ip=?, posts=posts+1 WHERE id=?", (_iso(now), ip, gw["id"]))
        if self.on_new_station:
            for s in new_stations:
                try:
                    self.on_new_station(gw["group_name"], s, gw["label"])
                except Exception:
                    log.exception("new-station notice")
        if time.time() - self._pruned > 86400:
            self.prune()
        return {"gateway": gw["id"], "group": gw["grp"], "counts": counts, "results": results}

    def _one(self, gw, r, now, lo, hi, new_stations):
        if not isinstance(r, dict):
            return {"result": "invalid", "why": "not an object"}
        sid = r.get("station")
        if not isinstance(sid, str) or not ID_RE.match(sid):
            return {"result": "invalid", "why": "station must be 1-40 of A-Z a-z 0-9 _ . -"}
        try:
            t = datetime.fromisoformat(str(r.get("t", "")).replace("Z", "+00:00"))
            if t.tzinfo is None:
                raise ValueError
        except ValueError:
            return {"result": "invalid", "why": "t must be ISO 8601 with a time zone, e.g. 2026-12-01T20:31:00Z"}
        if t < lo:
            return {"result": "too_old", "why": f"older than {MAX_AGE_H} h"}
        if t > hi:
            return {"result": "in_future", "why": "timestamp ahead of server time; check the device clock"}
        vals = {}
        for k in FIELDS:
            v = r.get(k)
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                return {"result": "invalid", "why": f"{k} must be a number"}
            a, b = RANGES[k]
            if not a <= v <= b:
                return {"result": "out_of_range", "why": f"{k}={v} outside {a}..{b}"}
            vals[k] = float(v)
        lat, lon = r.get("lat"), r.get("lon")
        if lat is not None or lon is not None:
            if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (lat, lon)) \
                    or not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
                return {"result": "invalid", "why": "lat/lon missing, out of range or 0,0 (no GPS fix?)"}
        st_id = f"{gw['grp']}:{sid}"
        st = self._q("SELECT * FROM stations WHERE id=?", (st_id,))
        ts, nowiso = _iso(t), _iso(now)
        if not st:
            if lat is None:
                return {"result": "invalid", "why": "a new station's first reading needs lat/lon"}
            self.db.execute("INSERT INTO stations (id, grp, sid, first_seen, last_seen, gateway, lat, lon) VALUES (?,?,?,?,?,?,?,?)",
                            (st_id, gw["grp"], sid, nowiso, nowiso, gw["id"], lat, lon))
            new_stations.append({"id": st_id, "sid": sid, "lat": lat, "lon": lon, **vals})
            status = "pending"
        else:
            status = st[0]["status"]
            if status == "ignored":
                return {"result": "ignored_station", "why": "this station was set to ignored by an admin"}
            if lat is None:
                lat, lon = st[0]["lat"], st[0]["lon"]
        cur = self.db.execute(
            "INSERT OR IGNORE INTO readings (station, t, gateway, lat, lon, temp, rh, ws, gust, wd, rain1h, pres, batt, received) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (st_id, ts, gw["id"], lat, lon, *[vals.get(k) for k in FIELDS], nowiso))
        if not cur.rowcount:
            return {"result": "duplicate"}
        latest = self._q("SELECT MAX(t) t FROM readings WHERE station=?", (st_id,))[0]["t"]
        if latest == ts:  # position follows the newest reading (mobile stations)
            self.db.execute("UPDATE stations SET lat=?, lon=?, last_seen=?, gateway=? WHERE id=?", (lat, lon, nowiso, gw["id"], st_id))
        else:
            self.db.execute("UPDATE stations SET last_seen=? WHERE id=?", (nowiso, st_id))
        return {"result": "accepted", "status": status}

    def prune(self):
        self._pruned = time.time()
        with self.lock:
            self.db.execute("DELETE FROM readings WHERE t < ?", (_iso(_now() - timedelta(days=KEEP_DAYS)),))

    # ---- history: a range of readings for review (thinned for charts) and CSV ------------------------------
    def _station_info(self, st_id, admin):
        where = "s.id=?" if admin else f"s.id=? AND {self._public()}"
        rows = self._q(f"SELECT s.id, s.sid, s.name, s.status, s.private, s.lat, s.lon, s.last_seen, gr.name AS owner, "
                       f"gr.private AS group_private FROM stations s JOIN groups gr ON gr.id=s.grp WHERE {where}", (st_id,))
        return rows[0] if rows else None


    def _raw(self, st_id, t0, t1):
        return self._q("SELECT t, station, lat, lon, temp, rh, ws, gust, wd, rain1h, pres, batt, gateway FROM readings "
                       "WHERE station=? AND t>=? AND t<=? ORDER BY t", (st_id, _iso(t0), _iso(t1)))


    def history_range(self, public_id, t0, t1, admin=False):
        """One station's readings for review. None if it doesn't exist or isn't visible to this reader."""
        st_id = public_id[5:] if public_id.startswith("crew:") else public_id
        with self.lock:
            info = self._station_info(st_id, admin)
            if not info:
                return None
            rows = self._raw(st_id, t0, t1)
        bucket = 0
        if len(rows) > MAX_POINTS:
            span_min = (t1 - t0).total_seconds() / 60
            bucket = next((b for b in BUCKETS_MIN if span_min / b <= MAX_POINTS), BUCKETS_MIN[-1])
            rows = _bucket(rows, bucket)
        else:
            rows = [{k: r[k] for k in r if k not in ("station", "gateway")} for r in rows]
        return {"id": "crew:" + st_id, "sid": info["sid"], "name": info["name"] or info["sid"], "owner": info["owner"],
                "status": info["status"], "private": bool(info["private"] or info["group_private"]),
                "lat": info["lat"], "lon": info["lon"], "last_seen": info["last_seen"], "bucket_min": bucket, "rows": rows}


    def history_csv(self, public_ids, t0, t1, admin=False):
        """Raw readings of one or more stations as CSV text (no thinning). Stations not visible are skipped."""
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(("time_utc", "station", "name", "lat", "lon", "temp_c", "rh_pct", "wind_kmh", "gust_kmh", "wind_dir_deg",
                    "rain_1h_mm", "pressure_hpa", "battery_v", "gateway"))
        n = 0
        with self.lock:
            for pid in public_ids:
                st_id = pid[5:] if pid.startswith("crew:") else pid
                info = self._station_info(st_id, admin)
                if not info:
                    continue
                for r in self._raw(st_id, t0, t1):
                    w.writerow((r["t"], info["sid"], info["name"] or "", r["lat"], r["lon"], r["temp"], r["rh"], r["ws"],
                                r["gust"], r["wd"], r["rain1h"], r["pres"], r["batt"], r["gateway"]))
                    n += 1
        return buf.getvalue(), n

    # ---- public views (shaped like obs.py's stations) -----------------------------------------------------
    def _public(self):
        return ("s.status='approved' AND s.private=0 AND gr.private=0")

    def latest(self):
        cutoff = _iso(_now() - timedelta(hours=PUBLIC_KEEP_H))
        with self.lock:
            rows = self._q(
                "SELECT s.id, s.sid, s.name, gr.name AS owner, r.* FROM stations s JOIN groups gr ON gr.id=s.grp "
                "JOIN readings r ON r.station=s.id AND r.t=(SELECT MAX(t) FROM readings WHERE station=s.id) "
                f"WHERE {self._public()} AND r.t>=?", (cutoff,))
        out = []
        for r in rows:
            out.append({"id": "crew:" + r["station"], "name": r["name"] or r["sid"], "src": "CREW", "owner": r["owner"],
                        "provisional": True, "lat": round(r["lat"], 5), "lon": round(r["lon"], 5),
                        "t": r["t"], "temp": r["temp"], "rh": None if r["rh"] is None else round(r["rh"]),
                        "ws": r["ws"], "wd": None if r["wd"] is None else round(r["wd"]), "gust": r["gust"],
                        "rain1h": r["rain1h"], "pres": r["pres"]})
        return out

    def history(self, public_id, hours=24):
        st_id = public_id[5:] if public_id.startswith("crew:") else public_id
        with self.lock:
            ok = self._q(f"SELECT 1 FROM stations s JOIN groups gr ON gr.id=s.grp WHERE s.id=? AND {self._public()}", (st_id,))
            if not ok:
                return []
            return self._q("SELECT t, temp, rh, ws, wd, gust, rain1h, lat, lon FROM readings WHERE station=? AND t>=? ORDER BY t",
                           (st_id, _iso(_now() - timedelta(hours=hours))))

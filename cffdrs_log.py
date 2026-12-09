"""Daily CFFDRS log per area: CWFIS's observed noon weather and FWI System values, kept for season review.

CWFIS's daily grids for past days are interpolated station observations (noon LST). This logs each area's
row from cwfis.area_daily (point values plus the worst FWI and danger in the box) for every past day, into
SQLite (data/cffdrs.db), back to FW_CFFDRS_FROM (default 1 Jan of last year):

- newest first, so the recent record fills in before the deep backfill;
- a few area-days per pass with a pause between them (each area-day is 12 WCS requests), so a full backfill
  of 13 areas x ~2 years takes most of a day and stays polite to CWFIS;
- the last REFRESH_DAYS are fetched again each day, since CWFIS can revise yesterday;
- CWFIS only runs in fire season, so winter days come back empty and are kept as "no data" rows so they
  aren't asked for again. An empty day between April and October may be before or after CWFIS's season
  (it starts and stops on dates that vary by year) or an outage: it is kept as "no data" only if CWFIS still
  returns a day it had before; otherwise the pass stops and tries again in an hour. Such rows are asked
  for again weekly until a month after the day, in case CWFIS filled it in late.
- A server error from CWFIS is an outage: the pass stops without storing anything.
"""
import logging
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone

import cwfis

log = logging.getLogger("cffdrs_log")

COLS = ("temp", "rh", "ws", "wdir", "precip", "ffmc", "dmc", "dc", "isi", "bui", "fwi", "fdr", "fwi_max", "fdr_max", "cell_km")
REFRESH_DAYS = 3
PER_PASS = 40            # area-days per pass
PAUSE_S = 2.0            # between area-days
PASS_EVERY_S = 120       # while backfilling; once caught up, hourly
SEASON_MONTHS = range(4, 11)
MAX_EMPTY_IN_SEASON = 4  # only when there is no earlier day with data to check CWFIS against
RECHECK_DAYS = 7         # an empty fire-season day is asked for again this often...
RECHECK_UNTIL = 30       # ...until this many days after it
_SCHEMA = f"""CREATE TABLE IF NOT EXISTS cffdrs (
  area TEXT NOT NULL, date TEXT NOT NULL, fetched TEXT NOT NULL, nodata INTEGER NOT NULL DEFAULT 0,
  {", ".join(c + " REAL" for c in COLS)},
  PRIMARY KEY (area, date))"""


def _from_date(today):
    s = os.environ.get("FW_CFFDRS_FROM")
    return date.fromisoformat(s) if s else date(today.year - 1, 1, 1)


class CffdrsLog:
    def __init__(self, db_path, areas_fn, today_fn):
        self.db_path, self.areas_fn, self.today_fn = str(db_path), areas_fn, today_fn
        self.lock = threading.Lock()
        self.state = {"at": None, "added": 0, "missing": None, "stopped": None}
        with self._db() as db:
            db.execute(_SCHEMA)

    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def todo(self):
        """[(area, date)] still to fetch, newest first: missing days, plus the last REFRESH_DAYS if not fetched today."""
        today = self.today_fn()
        first, last = _from_date(today), today - timedelta(days=1)
        stamp = datetime.now(timezone.utc).date().isoformat()
        out = []
        with self._db() as db:
            for area in self.areas_fn():
                have = {r["date"]: (r["fetched"], r["nodata"]) for r in
                        db.execute("SELECT date, fetched, nodata FROM cffdrs WHERE area=?", (area["id"],))}
                d = last
                while d >= first:
                    iso = d.isoformat()
                    recent = (last - d).days < REFRESH_DAYS
                    if iso not in have or (recent and have[iso][0][:10] < stamp) or self._recheck(d, *have[iso]):
                        out.append((area, d))
                    d -= timedelta(days=1)
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    @staticmethod
    def _recheck(d, fetched, nodata):
        """An empty fire-season day fetched within a month of it: ask again weekly in case CWFIS filled it in."""
        if not nodata or d.month not in SEASON_MONTHS:
            return False
        f = date.fromisoformat(fetched[:10])
        return (f - d).days < RECHECK_UNTIL and (date.today() - f).days >= RECHECK_DAYS

    def _reference(self, area):
        """The latest day CWFIS had data for, for this area or any: (area, date) or None."""
        with self._db() as db:
            r = (db.execute("SELECT area, MAX(date) d FROM cffdrs WHERE nodata=0 AND area=?", (area["id"],)).fetchone())
            if not r or not r["d"]:
                r = db.execute("SELECT area, date d FROM cffdrs WHERE nodata=0 ORDER BY date DESC LIMIT 1").fetchone()
        if not r or not r["d"]:
            return None
        ref = next((a for a in self.areas_fn() if a["id"] == r["area"]), None)
        return (ref, date.fromisoformat(r["d"])) if ref else None

    def cwfis_answering(self, area):
        """True if CWFIS still returns a day it had before (so an empty day is really empty), False if not,
        None if there is no such day to check against yet."""
        ref = self._reference(area)
        if not ref:
            return None
        a, d = ref
        x, y = cwfis._to_lcc(a["lon"], a["lat"])
        g = cwfis.fetch_grid("fwi", d, round(x) - 7000, round(y) - 7000, round(x) + 7000, round(y) + 7000, strict=True)
        return g is not None

    def fetch(self, area, d, keep_empty=False):
        """Fetch and store one area-day. Returns True if CWFIS had data for it.
        An empty fire-season day is only stored with keep_empty (once CWFIS is known to be answering)."""
        rows = cwfis.area_daily(area, d, d, strict=True)  # an outage raises, so it is never stored as "no data"
        row = rows[0] if rows else None
        if row is None and d.month in SEASON_MONTHS and not keep_empty:
            return False
        vals = [None if row is None else row.get(c) for c in COLS]
        with self.lock, self._db() as db:
            db.execute(f"INSERT OR REPLACE INTO cffdrs (area, date, fetched, nodata, {', '.join(COLS)}) "
                       f"VALUES (?,?,?,?,{','.join('?' * len(COLS))})",
                       (area["id"], d.isoformat(), datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        int(row is None), *vals))
        return row is not None

    def run_pass(self, stop=None):
        todo = self.todo()
        added = empty = 0
        stopped = None
        answering = "unknown"  # checked once per pass, at the first empty fire-season day
        for area, d in todo[:PER_PASS]:
            if stop is not None and stop.is_set():
                break
            try:
                ok = self.fetch(area, d)
            except Exception as e:  # CWFIS down or unreachable: try again in an hour
                stopped = f"CWFIS isn't answering ({str(e)[:100]}); last tried {area['id']} {d}"
                break
            if ok:
                added, empty = added + 1, 0
            elif d.month in SEASON_MONTHS:
                if answering == "unknown":
                    try:
                        answering = self.cwfis_answering(area)
                    except Exception as e:
                        stopped = f"CWFIS isn't answering ({str(e)[:100]})"
                        break
                if answering is False:
                    stopped = f"CWFIS returned nothing, even for a day it had before (last tried {area['id']} {d})"
                    break
                if answering:  # CWFIS is fine, it just has no grid for that day: outside its season
                    self.fetch(area, d, keep_empty=True)  # cached, so no new requests
                    continue
                empty += 1
                if empty >= MAX_EMPTY_IN_SEASON:
                    stopped = f"CWFIS returned nothing for {empty} fire-season days in a row (last {area['id']} {d})"
                    break
            if stop is not None:
                stop.wait(PAUSE_S)
        self.state = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "added": added,
                      "missing": max(0, len(todo) - PER_PASS), "stopped": stopped}
        if stopped:
            log.warning("cffdrs log pass stopped: %s", stopped)
        return self.state

    def loop(self, stop):
        stop.wait(90)
        while not stop.is_set():
            try:
                st = self.run_pass(stop)
            except Exception as e:
                log.warning("cffdrs log pass failed: %s", e)
                st = {"missing": 1, "stopped": str(e)}
            stop.wait(PASS_EVERY_S if st.get("missing") and not st.get("stopped") else 3600)

    # ---- reading it back ----
    def daily(self, area_ids, d0, d1):
        """{area: [{date, temp, ..., fwi_max, fdr_max}]} for days CWFIS had data."""
        q = ",".join("?" * len(area_ids))
        out = {a: [] for a in area_ids}
        with self._db() as db:
            for r in db.execute(f"SELECT * FROM cffdrs WHERE area IN ({q}) AND date BETWEEN ? AND ? AND nodata=0 "
                                f"ORDER BY area, date", (*area_ids, d0.isoformat(), d1.isoformat())):
                out[r["area"]].append({"date": r["date"], **{c: r[c] for c in COLS}})
        return out

    def coverage(self):
        """Per area: first and last logged day with data, days with data, days checked."""
        with self._db() as db:
            return {r["area"]: {"first": r["f"], "last": r["l"], "days": r["n"], "checked": r["c"]} for r in db.execute(
                "SELECT area, MIN(CASE WHEN nodata=0 THEN date END) f, MAX(CASE WHEN nodata=0 THEN date END) l, "
                "SUM(1-nodata) n, COUNT(*) c FROM cffdrs GROUP BY area")}


def summarize(rows):
    """Fire-season numbers from daily rows: days logged, peak FWI/BUI/DC and dates, days High or worse
    (point and worst cell in the box), first and last High+ day."""
    if not rows:
        return {"days": 0}

    def peak(k):
        r = max((r for r in rows if r.get(k) is not None), key=lambda r: r[k], default=None)
        return (r[k], r["date"]) if r else (None, None)
    hi = [r for r in rows if (r.get("fdr") or 0) >= 2]
    hi_box = [r for r in rows if (r.get("fdr_max") if r.get("fdr_max") is not None else r.get("fdr") or 0) >= 2]
    (fwi, fwi_d), (bui, bui_d), (dc, dc_d), (fwx, _) = peak("fwi"), peak("bui"), peak("dc"), peak("fwi_max")
    return {"days": len(rows), "first": rows[0]["date"], "last": rows[-1]["date"],
            "peak_fwi": fwi, "peak_fwi_date": fwi_d, "peak_fwi_box": fwx, "peak_bui": bui, "peak_bui_date": bui_d,
            "peak_dc": dc, "peak_dc_date": dc_d, "high_days": len(hi), "high_days_box": len(hi_box),
            "first_high": hi[0]["date"] if hi else None, "last_high": hi[-1]["date"] if hi else None,
            "rain_mm": round(sum(r.get("precip") or 0 for r in rows), 1)}

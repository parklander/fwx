"""Daily CFFDRS log per area: CWFIS's observed noon weather and FWI System values, kept for season review.

CWFIS's daily grids for past days are interpolated station observations (noon LST). This logs each area's
row from cwfis.area_daily (point values plus the worst FWI and danger in the box) for every past day, into
SQLite (data/cffdrs.db), back to FW_CFFDRS_FROM (default 1 Jan of last year):

- newest first, so the recent record fills in before the deep backfill;
- a few area-days per pass with a pause between them (each area-day is 12 WCS requests), so a full backfill
  of 13 areas x ~2 years takes most of a day and stays polite to CWFIS;
- the last REFRESH_DAYS are fetched again each day, since CWFIS can revise yesterday;
- CWFIS only runs in fire season, so winter days come back empty and are kept as "no data" rows so they
  aren't asked for again. An empty day between April and October is more likely an outage: the pass stops
  after a few of those without storing them.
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
MAX_EMPTY_IN_SEASON = 4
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
                have = {r["date"]: r["fetched"] for r in db.execute("SELECT date, fetched FROM cffdrs WHERE area=?", (area["id"],))}
                d = last
                while d >= first:
                    iso = d.isoformat()
                    recent = (last - d).days < REFRESH_DAYS
                    if iso not in have or (recent and have[iso][:10] < stamp):
                        out.append((area, d))
                    d -= timedelta(days=1)
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    def fetch(self, area, d):
        """Fetch and store one area-day. Returns True if CWFIS had data for it."""
        rows = cwfis.area_daily(area, d, d)
        row = rows[0] if rows else None
        if row is None and d.month in SEASON_MONTHS:
            return False  # likely an outage, don't store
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
        for area, d in todo[:PER_PASS]:
            if stop is not None and stop.is_set():
                break
            try:
                ok = self.fetch(area, d)
            except Exception as e:
                stopped = f"{area['id']} {d}: {str(e)[:120]}"
                break
            if ok:
                added, empty = added + 1, 0
            elif d.month in SEASON_MONTHS:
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

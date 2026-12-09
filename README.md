# CWFIS Fire Weather Forecast

A small web page with three pickers (area, date, layer) over a map of the CWFIS daily fire weather grids, plus a forecast PDF for the selected area. Fire weather comes from the Canadian Wildland Fire Information System (NRCan), the point forecast from ECCC's GEM models via Open-Meteo, and alerts from Environment and Climate Change Canada. The only model downloads are the RDPS wind and precipitation for the map overlays.

- **Map:** the CWFIS layer (FWI, ISI, FFMC, BUI, DMC, DC, fire danger, head fire intensity) for the chosen date, straight from CWFIS's WMS, with its legend. The area's reference point and bounding box are drawn on top.
- **Forecast PDF:** for the chosen area, from the day before the selected date to the end of the CWFIS forecast (up to 12 days). It includes:
  - noon temperature, RH, wind and rain, the FWI System codes and indices, and the CWFIS fire danger, at the area's reference point;
  - the highest FWI and danger of any cell in the area's bounding box;
  - an FWI chart coloured by danger, and the source notes.

## Running your own copy

Most bases don't need one: asking to be added to [fwx.rtams.ca](https://fwx.rtams.ca) is one entry in `aois.json`, and you get every improvement as it's made. Run your own copy when it has to sit on your own network or under your own control.

No licence has been chosen for this code yet, so ask before reusing it.

### What you need

- **A small Linux server.** The smallest DigitalOcean droplet is enough (Ubuntu). A domain is optional: without one, the setup script uses `<ip>.sslip.io` with a real HTTPS certificate.
- **Outbound internet** from the server to CWFIS (`cwfis.cfs.nrcan.gc.ca`, `geoserver.cwfif.nrcan.gc.ca`), ECCC (`dd.weather.gc.ca`, `geo.weather.gc.ca`, `api.weather.gc.ca`, `weather.gc.ca`, `eer.cmc.ec.gc.ca`), Open-Meteo (`api.open-meteo.com`), NASA FIRMS (`firms.modaps.eosdis.nasa.gov`), BlueSky (`firesmoke.ca`), Manitoba's fire weather stations (`www.gov.mb.ca`), and GitHub (`api.github.com`) if the weekly report is on. Users' browsers also load map tiles from Esri, OpenStreetMap and ECCC GeoMet directly.
- **A NASA FIRMS key** (free, [request one here](https://firms.modaps.eosdis.nasa.gov/api/map_key/)) for the satellite hotspot layer.
- **Optional:** a *private* GitHub repo and a fine-grained token with Contents read/write on it, for the weekly report.

### Install

Push this code to your own GitHub repo, point your domain's DNS at the server if you have one, then on the server as root:

```
curl -fsSLO <raw URL of deploy/setup.sh in your repo>
bash setup.sh https://github.com/<you>/<repo>.git fireweather.example.ca
```

This creates a `fwx` user, installs the app in `/opt/cwfis-forecast` with its own Python environment, and sets up the `cwfis-forecast` service and Caddy (HTTPS). To update later, push to your repo and run `bash /opt/cwfis-forecast/deploy/update.sh`, which pulls, installs any new requirements and restarts. Logs: `journalctl -u cwfis-forecast -f`.

### Settings

Settings are environment variables on the service, never in git. Set them with `systemctl edit cwfis-forecast`, one `Environment=NAME=value` line each under `[Service]`, then `systemctl restart cwfis-forecast`. Check them with `systemctl show cwfis-forecast -p Environment`.

| Setting | Default | What it does |
|---|---|---|
| `FW_TZ` | `America/Winnipeg` | The local day: "today" in the PDF, season dates, times on the page |
| `FIRMS_MAP_KEY` | none | NASA FIRMS key. Without it the hotspot layer is empty; reported fires still work |
| `FW_ADMIN_TOKEN` | none | Turns on `/admin` (data feeds, usage, weekly report) and `/admin/stations`. Use a long random key: `openssl rand -hex 16` |
| `FW_ABOUT_CONTACT` | Rob, RTA Sustainability Officer, CFB Shilo | The contact line on `/about`. **Change it for your copy** |
| `FW_ABOUT_EMAIL` | none | An email address shown on `/about`. It's public |
| `FW_CONTACT` | `https://fwx.rtams.ca` | The contact the server gives browsers' push services. Set it to your own site or a `mailto:` |
| `FW_REPORT_REPO` | none | `owner/name` of a **private** repo for the weekly report (it refuses a public one) |
| `FW_REPORT_TOKEN` | none | Fine-grained GitHub token, Contents read/write on that repo only |
| `FW_EER_REGION` | `MB_ON_South` | The regional EER smoke plume run shown as its own layer. Other runs are listed [here](https://eer.cmc.ec.gc.ca/mandats/AutoSim/Fire/latest/Canada/latest/shp/) (e.g. `AB_SK_South`, `BC_South`). Empty turns it off |
| `FW_SMOKE_ELEVATED`, `FW_SMOKE_HIGH` | `35`, `100` | PM2.5 (µg/m³) for the smoke alert levels |
| `FW_WIND_HOURS` | `48` | How far ahead the RDPS wind, precipitation and pressure go |

On/off switches (`1` on, `0` off; all on unless noted): `FW_RDPS` (also read as `FW_WIND`; RDPS wind, precipitation and pressure downloads), `FW_SMOKE` (all smoke downloads), `FW_SMOKE_PUSH` (push notifications for smoke alerts), `FW_FIRES` (hotspots and reported fires), `FW_FIRE_PUSH` (push for new fires near an area; **off** by default), `FW_OBS` (station observations), `FW_HEALTH` (the data feed watchdog), `FW_REPORT` (the weekly report).

### Your bases

Edit [aois.json](aois.json); changes show up on the next page load without a restart. Each area has:

- `id`, `name`, `prov`, and a reference point `lat`, `lon` (used for the point forecast and nearest stations);
- `bbox` [west, south, east, north]: the area box for the worst cell, snow cover, hotspots, smoke and the map outline;
- `alert_feed` (optional): the ECCC alert region code (see *Alerts and notifications*); without it, alerts are looked up at the reference point;
- `season` (optional): `{"green_up": "05-20", "cured": "09-15"}` (MM-DD), the grass dates for the seasonal status, if yours differ from the defaults in [status.py](status.py).

`default` at the top is the area the page opens on before a visitor picks their own base. The thresholds behind the base status (gusts, RH, crossover, grass season and so on) are the `RULES` at the top of [status.py](status.py).

### After it's running

1. Open `https://<your site>/admin#t=<FW_ADMIN_TOKEN>` on your phone and tap **Send FWX problems to this device**, so you hear when a data feed fails.
2. Add an outside uptime check on your site (DigitalOcean Uptime, or any other). The server can't tell you when it's down itself.
3. Set your own contact on the about page (`FW_ABOUT_CONTACT`, `FW_ABOUT_EMAIL`), and read `/about` through: it tells visitors what's recorded.
4. Crew weather stations: gateways get their keys at `/admin/stations`. See [stations.py](stations.py) for how they post readings to `/api/ingest`.

### What stays on the server

Everything below is in `data/`, which git ignores. Back it up (DigitalOcean backups, or a copy of the folder) and **don't share it**:

- the push notification key pair and every device's subscription;
- the usage log, kept about four months: IP addresses, pages, bases, layers, features used, visit times and feedback;
- the alert acknowledgement log from the alert panel;
- crew station gateways (only hashes of their keys) and readings;
- data feed health history, weekly reports and the daily snow cover history;
- downloaded model data (RDPS, smoke), which is rebuilt on its own if lost.

If you run a copy, the visitor records are yours to look after: keep `/about` accurate about what's collected, and keep the admin key private.

## Area panel

Picking an area (from the list, or by tapping it on the map) opens a panel at the bottom of the screen, beside the map on wider screens, with four tabs:

- **Forecast:** the next 24 hours hour by hour, and a 7-day outlook (high/low, rain, wind and gusts, lowest RH, peak FWI) from ECCC's GEM models via [Open-Meteo](https://open-meteo.com/) (`gem_seamless`: HRDPS, then RDPS, then GDPS).
- **Fire weather:** hourly meteograms for temperature, RH, wind and gusts, rain, FFMC and FWI over 48 hours, 3 days or 7 days. Touch or hover any chart to read every value at that hour.
- **FWI 3 days:** CWFIS's daily values for today, tomorrow and the day after: danger class, FWI, the area's worst cell, ISI, BUI, FFMC, DMC, DC and noon weather.
- **Rx:** each forecast hour from 0600 to 2100 checked against prescribed burn limits, as a timeline per day (3 or 7 days): green **GO** (within every enabled limit), yellow **CAUTION** (within every limit but close to one), red **NO-GO** (outside at least one), grey where a value isn't forecast yet. The ignition period (default 1100–1700) is outlined. Each day gets a verdict, its GO windows and the limits that stopped it most often. Tapping an hour shows every value with ✓, ! or ✗.

  The default limits are the fire-modeling viewer's prescription (Annex A): temperature 10–24 °C, RH 20–45 %, wind ≤ 22 km/h, FFMC 77–90, ISI 4–7, FWI < 12, DMC < 25, DC < 210, BUI < 30. Gusts, wind direction and rain in the hour are there but off. *Prescription limits* edits them and turns them on or off, and they're saved in the browser for each area. The caution margins are ±2 °C, ±5 % RH, 3 km/h wind, 5 km/h gusts, 15° direction, 1 FFMC, 0.5 ISI, 1 FWI, 2 DMC, 15 DC and 3 BUI.

  Weather and hourly FFMC, ISI and FWI are the Fire weather tab's. DMC, DC and BUI are CWFIS's daily values, so hours past the end of the CWFIS forecast are grey while those limits are on. Atmospheric stability, ventilation index and air quality, which the fire-modeling prescription also checks, aren't available here.

The hourly FFMC, ISI and FWI in the first two tabs are calculated by this app ([wxpoint.py](wxpoint.py)), not by CWFIS. They start from CWFIS's daily FFMC at noon yesterday and step through the Open-Meteo hourly weather with the hourly FFMC equations (Van Wagner 1977, as in the cffdrs package's `hffmc`), using CWFIS's daily BUI. They show the shape of the day: overnight recovery, the afternoon peak, the effect of rain.

## Basemap

The **Basemap** setting picks the map underneath. The choices are Esri's **Dark gray** canvas (the default), Esri **Imagery** and **OpenStreetMap**. The Esri maps put their place names above the fire weather, satellite and precipitation layers. On the two dark maps, area outlines are drawn light and wind streaks are drawn white. Esri basemaps are used under the [Esri terms of use](https://www.esri.com/en-us/legal/terms/full-master-agreement), linked in the map's attribution.

## Satellite

The **Layer** list has a *Satellite (GOES)* group with **Natural colour**: the latest GOES 1 km image from ECCC GeoMet (WMS), new every 10 minutes. In it land is green-brown, water clouds are white, ice clouds and snow are cyan, and smoke is a grey-tan haze. The image is blank at night. The map uses GOES-West when it's centred west of 105° W, where that satellite sees at a much better angle, and GOES-East elsewhere. The date picker is greyed out while it's showing, and wind streaks turn white over it. The server only looks up each layer's latest image time ([goes.py](goes.py), cached 5 minutes); the browser fetches the images from GeoMet directly.

## Lightning

[lightning.py](lightning.py) ingests ECCC's Canadian Lightning Detection Network grids from the MSC Datamart (`{YYYYMMDD}T{HHmm}Z_MSC_Lightning_2.5km.tif`, one per 10 minutes, 24 h kept), checking every 2 minutes. Each file is flash density (cloud-to-ground and in-cloud) per 2.5 km cell, normalised by cell area and period, so flashes ≈ density × cell area × 10 min. ECCC doesn't document the grid's projection; rasterio reads it from the file.

- **Map (Fires → Lightning):** every cell with flashes in the last 10 min, hour, 3 h or 24 h, as circles sized by flashes and coloured by age; hover for the count and period. Served as data (`/api/lightning?minutes=…&bbox=…`), not map images.
- **Log:** every cell inside or within `FW_LTG_NEAR_KM` (default 25 km) of an area's box is kept for good in `data/lightning.db`, for holdover-fire checks and the season review. `/api/lightning/area/<id>?hours=…` gives totals, nearest and last strike and each period; `/api/lightning/area/<id>.csv?days=…` every logged cell.
- **Notifications:** `FW_LTG_PUSH=1` pushes new lightning inside or near an area to its subscribers, at most once an hour per area.
- **/review** adds lightning days (inside the box, and near) per base and a daily flash chart.

`FW_LIGHTNING=0` turns it off. ([product](https://eccc-msc.github.io/open-data/msc-data/lightning/readme_lightning_en/))

## Wind and precipitation (RDPS)

**Wind** (Off, Particles, Arrows) draws ECCC's RDPS 10 m wind over the map: animated streaks that flow with the wind (faster is darker and heavier, red above about 55 km/h; white over the satellite image), or arrows pointing downwind.

**Precip** (Off, Rate by type) colours the RDPS precipitation that falls in the hour ending at the time shown, with the same types, colours and labels as the fire-modeling viewer: one intensity ramp each for rain, rain/snow mix, freezing rain, ice pellets and snow, from 0.05 mm/h (faint) upward, and nothing where it's dry. The key under the hour bar runs 0.1 → 10 mm/h for each type.

**Precip → Snow from now** adds up the snow from the current hour to the hour on the bar: each hour's RDPS precipitation classed as snow, plus half of any rain/snow mix, shown as snowfall at 10:1 (1 mm of water ≈ 1 cm of snow). The page works it out from the same hourly frames, so the server does nothing extra. The colours run from pale blue at 1 cm to deep purple at 50 cm or more, and the readout gives the total at the pointer, e.g. "Snow since now ≈ 12 cm".

Both use a bar at the top of the map that steps through the hours from now to 48 hours ahead (−1h / +1h, or ▶ to play them). Hovering or tapping the map shows the values there, e.g. "Snow 0.8 mm/h · 24 km/h from NW (315°)".

The server ([rdps.py](rdps.py)) checks the MSC Datamart every 10 minutes for a newer RDPS run. Once a run's files reach 48 hours past now, it downloads for each hour `WindSpeed_AGL-10m`, `WindDir_AGL-10m`, `Precip-Accum_Sfc`, `PrecipType-Instant_Sfc` and `AirTemp_AGL-2m` (about 260 GRIB2 files), regrids them from the rotated lat-lon grid onto a Web Mercator raster over Canada, and keeps one-byte frames in `data/rdps/`:

- wind speed (km/h) and direction (2° steps);
- precipitation: rate = this hour's accumulation minus the last hour's, and type = the RDPS instantaneous type, or, where it stopped by the end of the hour, the 2 m temperature (≤ 0 °C snow, < 2 °C mix, else rain), as in fire-modeling's `precip.py`. Rate and type share one byte: 50 rate steps per type on a log scale from 0.05 to 50 mm/h.

Only the newest complete run is kept, and the previous one is served until the next has fully arrived. The browser fetches one hour at a time (up to three small frames). Until the first run is in, the page re-checks every 30 seconds.

RDPS has no 2 m wind. 10 m is the height the FWI System, the FBP System and CWFIS use.

`FW_RDPS=0` turns the downloads off. `FW_WIND_HOURS` (default 48) sets how far ahead they go.

## Snow depth (ECCC)

The **Layer** list has two snow depth layers from ECCC's MSC GeoMet map service ([snowdepth.py](snowdepth.py) reads each one's current time window):

- **Snow on ground (CaLDAS analysis):** `CaLDAS-NSRPS_2.5km_SnowDepth`, the CaLDAS-NSRPS land-surface analysis of snow on the ground, 2.5 km, every 3 hours. The map shows the latest analysis. ([product](https://eccc-msc.github.io/open-data/msc-data/nwp_caldas-nsrps/readme_caldas-nsrps_en/))
- **Snow depth forecast (HRDPS):** `HRDPS.CONTINENTAL_SD`, hourly, about 48 hours ahead, starting from the CaLDAS analysis and adding new snowfall and melt. It follows the hour on the wind/precip bar when that's open, otherwise the hour nearest now. ([product](https://eccc-msc.github.io/open-data/msc-data/nwp_hrdps/readme_hrdps_en/))

Both use GeoMet's `SNOWDEPTH` style and legend. If a layer's newest model run is more than 18 hours old, the legend says ECCC hasn't updated it. Data Source: Environment and Climate Change Canada ([licence](https://eccc-msc.github.io/open-data/licence/readme_en/)).

## Season review (/review)

Two background logs, kept in `data/` for reviewing a season (1 Aug – 31 Jul) base by base:

- **Snow** ([snowdepth.py](snowdepth.py) `SnowLog`, `data/snow.db`): every 3 hours, for each area in `aois.json`, the area's mean and deepest snow depth, the % of the area under 1 cm or more and the cell count from every CaLDAS analysis in GeoMet's window not yet logged (so an outage only loses analyses older than the window), from the HRDPS hour nearest now, and the median snow depth at stations within 60 km. The earlier daily samples in `snow_history.json` are imported once as `legacy`. Summary numbers over the bbox, not the grid cells.
- **CFFDRS** ([cffdrs_log.py](cffdrs_log.py), `data/cffdrs.db`): CWFIS's daily observed noon weather and FWI System values at each base (plus the worst FWI and danger in the box), backfilled newest first to `FW_CFFDRS_FROM` (default 1 Jan of last year), 40 base-days per pass with a 2 s pause between them; the last 3 days are refetched daily. Days CWFIS has no grid (outside its season) are stored as no-data; empty fire-season days are treated as an outage and retried.

`/review` shows every base's season: snow now, peak snow, snow-covered days (≥ 50 % covered), first and last cover, peak FWI, High+ danger days and peak BUI, with a sparkline; tapping a base charts its snow (each source), cover, FWI, BUI/DC and rain for the season, with a CSV of the days. `FW_SNOWLOG=0` and `FW_CFFDRSLOG=0` turn the logs off.

## Alerts and notifications

The server checks ECCC public weather alerts (warnings, watches, statements, including Special Air Quality Statements) for every area every 5 minutes:

- An area with an `alert_feed` code in `aois.json` (CFB Shilo uses `mbrm67`) reads that ECCC alert region's feed, the same one weather.gc.ca's warnings page uses. To find a code, open the region on weather.gc.ca/warnings and take it from its RSS link.
- Other areas use the MSC GeoMet alerts API at the area's reference point.

On the page, areas with alerts show ⚠ on the map, the **Alerts** button lists them, and the forecast PDF lists any alerts in effect at the top.

**🔔 Notify me** turns on push notifications on that device for the areas you tick (or all areas). They arrive even with the page closed, whenever ECCC issues a new alert, and tapping one opens the site on that area. Android and desktop browsers work directly. On iPhone or iPad, add the site to the Home Screen first (Share → Add to Home Screen) and turn notifications on from there; Apple only allows web notifications for installed sites.

The server keeps its notification key, the subscriptions and the alerts it has already announced in `data/`, which isn't in git. Alerts already in effect when the server first starts aren't announced, and neither are alerts that were already announced before a restart. `FW_CONTACT` (default `https://fwx.rtams.ca`) is the contact address sent to the browsers' push services.

## Run locally

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --port 8000
```

Open http://127.0.0.1:8000. On Windows use `.venv\Scripts\...`.

## Areas

[aois.json](aois.json) lists the areas: `id`, `name`, `prov`, the reference point `lat`/`lon`, and an optional `bbox` [west, south, east, north]. `default` is the one the page opens with. Edits show up on the next page load without a restart. The starting list is the bases from the fire-modeling viewer.

## Settings

All the settings are listed under *Running your own copy*. `FW_TZ` (default `America/Winnipeg`) sets which day counts as "today", which decides where the PDF switches from observed to forecast, and the time zone of the issue time.

## Deploy on DigitalOcean

The smallest droplet is plenty: the server queries CWFIS, keeps a short in-memory cache, and stores about 40 MB of RDPS frames. Push this folder to a GitHub repo, point a domain's DNS at the droplet (optional), then:

```
ssh root@<droplet-ip>
curl -fsSLO <raw URL of deploy/setup.sh in your repo>
bash setup.sh https://github.com/<you>/<repo>.git fireweather.example.ca
```

With no domain, it uses `<ip>.sslip.io` with a real HTTPS certificate. Updates: `bash /opt/cwfis-forecast/deploy/update.sh`. Logs: `journalctl -u cwfis-forecast -f`.

## Notes

- A full PDF is about 150 small WCS requests to CWFIS (12 grids × up to 12 days), which takes 10–30 s the first time. Results are cached for 3 hours.
- CWFIS doesn't label which dates are observations and which are forecast. The PDF treats dates before today as observed.
- The data access code comes from the fire-modeling viewer's `firewx.py`, which has been checked against CWFIS.

# situAID

[![CI](https://github.com/Qandeel-01/situAID/actions/workflows/ci.yml/badge.svg)](https://github.com/Qandeel-01/situAID/actions/workflows/ci.yml)

Real-time multi-hazard monitoring you can **chat with**: earthquakes, tropical cyclones, floods, volcanoes, droughts and wildfires on one map, one dashboard and one chat.

NASA FIRMS satellite fire detections flow into PostGIS every 30 minutes. An LLM agent answers natural-language questions, maps on-demand Sentinel-1 SAR flood extents via Google Earth Engine, estimates population exposure, and sends proactive Telegram alerts when new high-severity events are detected. A vector RAG store (pgvector) gives the agent memory of past events.

![Dashboard: current disasters, the people in each impact zone, and the disasters affecting the most people](docs/screenshots/dashboard.png)

| Impact of one disaster (map popup) | Satellite fires and pipeline status |
|---|---|
| ![Popup for a flood in Ecuador: 9.2 million people in the zone, facility counts and hospital names, with the zone outlined on the map](docs/screenshots/impact-popup.png) | ![Dashboard fire section: active fires, daily detections, largest fires and pipeline status](docs/screenshots/dashboard-fires.png) |

---

## Features

- **All major disaster types** — earthquakes (USGS) plus cyclones, floods, volcanoes, droughts and wildfires from [GDACS](https://www.gdacs.org/) (the UN/EC Global Disaster Alert and Coordination System), refreshed every 15 minutes with Green/Orange/Red alert levels and footprint polygons (cyclone wind zones, flood and drought areas)
- **Simulation studio** — play out an earthquake (shaking intensity and P/S waves), a wildfire (spread with wind and slope), a flood (rising water or storm surge), a tropical cyclone (a real storm's track and forecast, or a what-if storm) or a tsunami (travel time across the ocean and height on each coast) on real terrain anywhere on Earth, with the towns each one reaches; shown as 3D dot terrain or an exploded layer stack
- **3D globe and guided tour** — MapLibre globe with relief and satellite modes, a time slider back to 2015, and a short first-visit tour (reopen it with the **?** button)
- **Worldwide satellite fires** — every VIIRS (NOAA-20, NOAA-21, Suomi NPP) and MODIS detection on Earth from NASA FIRMS, refreshed every 30 minutes and served to the map as vector tiles: a heat map when zoomed out, one point per detection when zoomed in. Telegram fire alerts can be limited to a region (`ALERT_BBOX`)
- **People and facilities affected** — for every disaster, the people living in its impact zone (WorldPop 2020, 1 km, by country; by shaking intensity for earthquakes) and the hospitals, schools, fire and police stations, power plants, water works and airports inside it (OpenStreetMap). Shown in each map popup, ranked on the dashboard, and available to the chat agent
- **LLM agent** — ask questions in plain English; the agent geocodes, queries the database, and renders results on the map
- **Flood detection** — on-demand Sentinel-1 SAR change detection via Google Earth Engine; flood polygons stored in PostGIS and rendered as a toggleable map layer
- **Population exposure** — WorldPop 1 km raster sampled inside a configurable circular buffer
- **Fire clustering** — FIRMS pixels are grouped into fire incidents (PostGIS `ST_ClusterDBSCAN`) with ids that stay stable across ingest cycles, so the agent and alerts reason about fires, not satellite pixels
- **Proactive alerts** — one AI-written briefing (Claude or Gemini) per qualifying fire incident or flood, sent to a Telegram channel; never repeated for the same fire, retried if Telegram fails
- **RAG memory** — `all-MiniLM-L6-v2` embeddings stored in pgvector; the agent retrieves historical context with cosine similarity search
- **Document ingestion** — `POST /docs` stores any free-text field report in the vector store

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Docker Desktop (with Compose) | Engine must be running |
| [NASA FIRMS MAP key](https://firms.modaps.eosdis.nasa.gov/usfs/api/area/) | Free, instant |
| An AI key: [Anthropic](https://console.anthropic.com/) (paid) **or** [Gemini](https://aistudio.google.com/apikey) (free tier) | Powers the agent + alert briefings — see [AI provider](#ai-provider) |
| Google Earth Engine service account | Optional — only needed for flood detection |
| Telegram bot token + chat ID | Optional — only needed for alerts |

---

## Quick start

```bash
cp .env.example .env
# Fill in your keys — see .env.example for all variables
docker compose up --build
```

The API is up within seconds: the first FIRMS ingest runs in the background (check progress at `GET /health` → `ingest.running`), then repeats every 30 minutes. The fire map fills in once it finishes.

The backend runs on port `8000`, the React UI on port `5173` (or whichever host ports you configure in `docker-compose.yml`).

---

## AI provider

The chat agent and alert briefings run on either provider; set one key in `.env`:

| | Anthropic Claude | Google Gemini |
|---|---|---|
| Key | `ANTHROPIC_API_KEY` | `GEMINI_API_KEY` |
| Cost | Paid per use (about 1–2¢ per question) | Free tier, no card |
| Quality | Best tool use and answers | Good; free-tier daily limits are low |
| Model | `claude-sonnet-4-6` (agent), Haiku (briefings) | `GEMINI_MODEL`, default `gemini-flash-lite-latest`; falls back to `gemini-flash-latest` when overloaded |

If both keys are set, Claude is used; set `LLM_PROVIDER=gemini` to force Gemini. On the free tier, consider `ALERT_LLM_BRIEFINGS=false` so alert summaries don't use the daily quota the chat needs. `GET /health` reports the active provider under `llm`, and the dashboard shows it under *Pipeline status*.

---

## Chat examples

```
Any fires near Chakwal in the last 48 hours, and how many people are within 5 km?
Map the flooding around Nowshera at the end of August 2025.
What's burning near Kelowna today?
Were there any major fires in British Columbia last week?
```

The agent geocodes locations, queries the live events database, optionally runs Sentinel-1 SAR flood detection, and updates the map with fire markers and/or flood polygons.

---

## API reference

| Endpoint | Description |
|---|---|
| `GET /health` | Liveness check — `{"status":"ok","gee":bool,"ingest":{running, last_started, last_finished, last_inserted, last_error, next_run}}` |
| `GET /events` | GeoJSON of stored events — `?hazard=fire&hours=48&bbox=w,s,e,n` |
| `GET /history/summary` | Counts per year/month and type, with Orange/Red counts — `?group=year&hazard=flood&start=2015-01-01&country=Pakistan&min_alert=orange` |
| `GET /history/events` | GeoJSON of past disasters, most severe first — same filters plus `order=date&limit=500` |
| `GET /history/anomalies` | "Is this normal?": last N days vs the same window in earlier years — `?days=30&country=India` |
| `GET /hazards` | GeoJSON of current disasters (USGS, GDACS, FIRMS) — `?hazard=earthquake,cyclone&days=7&min_alert=orange&bbox=w,s,e,n&footprints=true` |
| `GET /tiles/fires/{z}/{x}/{y}.pbf` | Satellite fires as Mapbox vector tiles (layer `fires`, `?hours=48`): grid cells with `n` and max `frp` below zoom 6, single detections from zoom 6 |
| `GET /fires/summary` | Detections and fires in the last `?hours=48`, newest detection time and the FIRMS area |
| `GET /incidents` | GeoJSON of fire incidents (one polygon per fire) — `?hours=48&bbox=w,s,e,n&min_frp=0&limit=2000` |
| `GET /impact/{kind}/{id}` | People and facilities in a disaster's impact zone — `kind=hazard` (a `/hazards` id) or `fire` (an incident id), `?facilities=true`. The first call can take up to a minute |
| `GET /impact/ranking` | Current disasters by people in their impact zone — `?days=7&limit=20`; broad alert areas (> 300,000 km²) last, flagged `broad_area` |
| `POST /ingest` | Run the full pipeline now (FIRMS fetch → clustering → embed → alerts); `409` if a run is already in progress |
| `POST /chat` | LLM agent — `{"message": "...", "history": [...]}` |
| `POST /detect/flood` | Direct flood detection — `{"bbox":[w,s,e,n], "event_date":"YYYY-MM-DD"}` |
| `POST /docs` | Store a free-text document in the RAG vector store |
| `GET /alerts` | Recent alert feed — `?limit=50` |
| `GET /simulate/earthquake` | Shaking intensity grid, wave arrival per town — `?lat=&lon=&magnitude=7.8&depth_km=10` |
| `GET /simulate/wildfire` | Fire arrival time grid — `?lat=&lon=&hours=24&fuel=grass\|forest`; optional `wind_kmh, wind_from_deg, temp_c, rh` (otherwise the Open-Meteo forecast) |
| `GET /simulate/flood` | Water rise needed to flood each cell — `?lat=&lon=&max_rise_m=6&half_km=25` (a point in the sea means storm surge) |
| `GET /simulate/cyclone` | Wind swath of a cyclone — a real storm (`?hazard_id=` from `/hazards`, or a GDACS `event_id=`) or a what-if storm (`?lat=&lon=&heading_deg=315&speed_kmh=15&wind_kmh=200&hours=48`) |
| `GET /simulate/tsunami` | Tsunami travel time and coastal heights — `?lat=&lon=&magnitude=8.5&depth_km=20&hours=8` (an epicentre at sea) |
| `GET /simulate/scenarios` | Ready-made scenarios: current events plus historical and what-if presets |

---

## Telegram alerts setup

1. Open Telegram and message **@BotFather** → `/newbot` → copy the token
2. Add the bot to a group or message it directly
3. Visit `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat.id` from the response
4. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`

Alerts are dispatched after each ingest cycle:

- **Fires** — one alert per fire incident whose strongest pixel reaches `ALERT_FRP_MIN` MW and that was still burning within `ALERT_MAX_AGE_HOURS`. An incident is alerted once, including after it merges with a neighbouring fire.
- **Floods** — one alert per stored flood whose area reaches `ALERT_FLOOD_KM2_MIN` km², judged by when it was stored (a flood mapped today for last month's date still alerts).

"New" is judged by ingest time, not satellite pass time, because FIRMS near-real-time data arrives roughly 3 hours after the pass. If Telegram is configured but a send fails, the alert is retried next cycle; if Telegram is not configured, alerts still appear in the UI feed.

---

## Multi-hazard feeds

Every 15 minutes the backend fetches the USGS earthquake feed (M4.5+, past week) and GDACS events of every type, and upserts them into `hazard_events` (one row per disaster, updated in place as GDACS publishes new episodes). No keys are needed.

- **Alert levels:** GDACS Green/Orange/Red already accounts for population exposure. USGS PAGER levels are mapped onto the same scale (yellow → orange, orange/red → red).
- **Earthquakes in both feeds** are matched by place and time; the USGS record is kept and the GDACS alert level is attached to it.
- **Footprints:** cyclone wind-speed zones and flood, drought and volcano areas are fetched for new or changed events.
- **Alerts:** a GDACS Orange/Red event updated in the last 24 h, or an earthquake of at least `ALERT_EQ_MAG_MIN` (default 6.0), triggers one alert; tsunami flags are called out.
- **Map:** the icon shows the disaster type and the ring colour the alert level. GDACS wildfires are hidden by default because the FIRMS layer shows fires in more detail.

---

## Disaster history (worldwide)

On first start the backend loads the USGS and GDACS archives worldwide into `hazard_events`, in the background (the app works meanwhile; progress is in `/health` → `history` and on the History page):

- **USGS:** every earthquake of M5+ since `HISTORY_START_YEAR` (default 2015), one FDSN request per year: about 2,000 a year.
- **GDACS:** cyclones, floods, volcanoes and droughts month by month. GDACS returns at most 100 events per request, so a full month is split until it isn't. Earthquakes and wildfires are Orange/Red only: Green earthquakes are already in the USGS archive, and Green wildfires (hundreds a month) are better covered by the satellite fire layer.
- **Resumable:** each finished window is recorded in `backfill_progress`, so a restart continues where it stopped. A daily run refreshes the current year (USGS) and month (GDACS). The first load takes about 15–25 minutes; set `HISTORY_BACKFILL=false` to skip it.
- **Counting rule:** history counts earthquakes from M5 (`HISTORY_USGS_MIN_MAG`) so recent weeks, which also hold M4.5+ from the live feed, compare fairly with past years.

Where it shows up:

- **History page** (`#history`): range presets, a country filter and alert-level filter; "Is this normal?" cards comparing the last 30 days with the same 30 days of every earlier year; one chart per disaster type (click a bar to see those events on the map); the most severe events.
- **Map time slider:** browse the archive month by month; "Live" returns to the current feeds.
- **Chat:** `history_search` ("earthquakes over M6 in Turkey since 2015", "worst cyclones in Bangladesh") and `compare_to_normal` ("are there more floods than usual?").

---

## Simulations

All inputs are free and need no key: elevation from the AWS Terrain Tiles (cached in `TERRAIN_CACHE_DIR`, default the system temp folder), weather from Open-Meteo, towns from Natural Earth (loaded once into the `places` table; set `PLACES_URL=` empty to skip).

| Hazard | Model |
|---|---|
| Earthquake | Allen, Wald & Worden (2012) intensity prediction; P waves 6.0 km/s, S waves 3.5 km/s |
| Wildfire | Cheney et al. (1998) grassland or McArthur Mk5 forest spread rate, Alexander (1985) ellipse, slope factor; time-dependent shortest-path spread. The domain follows the wind |
| Flood | Priority-flood "connected bathtub": the rise at which water from the chosen point reaches each cell |
| Cyclone | A real storm's track from the GDACS advisories (every live storm and all 1,189 archived since 2015, with the official forecast), or a what-if storm through a chosen landfall point. Wind field: Holland (1980) profile with Willoughby & Rahn (2004) shape, radius of maximum wind fitted so the gale radius matches each advisory's, plus forward-motion asymmetry; what-if storms weaken over land (Kaplan & DeMaria 1995). Shows the peak-wind swath (Saffir-Simpson colours), the moving eye with its gale and hurricane-force rings, landfalls (each with a storm-surge link to the flood simulation) and when gales reach each town |
| Tsunami | First-wave travel time over real ocean depths at the shallow-water speed √(g·depth) (least-time path on 25-45 km cells), and the expected height on each coast from Abe's empirical relation (log H = Mw − log Δ − 5.55, levelling off far away), in the Pacific Tsunami Warning Center's threat bands. Closed seas and lakes the wave cannot reach are left out |

These are screening models: one fuel everywhere, no defences or drainage, no building damage; tsunami heights more than 1,000 km away are rough (marked ≈), because the fault's orientation and islands that shield a coast matter more there. Each result lists its assumptions under "Model and limits". Arrival times were checked against 2004 Sumatra and 2011 Tōhoku: within about 20% (for example Honolulu 7.7 h against the observed ~7.5 h).

| Cyclone: Hurricane Dorian, 2019 | Tsunami: Tōhoku, 2011 |
|---|---|
| ![Hurricane Dorian's track coloured by category, the peak-wind swath over the Bahamas, landfalls and the towns with gale-force winds](docs/screenshots/sim-cyclone.png) | ![The Tōhoku tsunami seven hours after the earthquake: the wave across the Pacific and expected heights on each coast](docs/screenshots/sim-tsunami.png) |

## Impact: people and facilities affected

| Disaster | Impact zone |
|---|---|
| Earthquake | Predicted shaking of intensity VI or more (the simulation's Allen, Wald & Worden model), split into VI, VII and VIII+ bands |
| Cyclone, flood, drought, wildfire | The GDACS alert footprint; without one, 100, 50, 100 or 10 km around the event |
| Volcano | 30 km around the volcano |
| Satellite fire | The fire's outline plus 5 km |

**People** are summed from the WorldPop 2020 UN-adjusted 1 km rasters of every country the zone touches. Each country's file (1-180 MB) is downloaded on first use and kept in `POP_CACHE_DIR`. Counts for current disasters are refreshed after each hazard feed cycle (`IMPACT_MAX_PER_CYCLE` per cycle, Orange/Red first). These are people *living in the zone*, not casualties; for very broad alert areas the count is an upper bound and is marked so.

**Facilities** come from OpenStreetMap through the Overpass API (`OVERPASS_URLS`, two public mirrors by default), looked up when an event is opened and cached for 7 days. Zones larger than `IMPACT_FACILITY_MAX_KM2` (150,000 km²) are skipped. OpenStreetMap coverage varies by country, so the counts are a minimum.

Results are cached in the `impacts` table and recomputed when the zone changes.

## Fire clustering

FIRMS reports one row per satellite pixel, so one wildfire appears as many detections. After every ingest, pixels detected in the last `CLUSTER_WINDOW_HOURS` are clustered with `ST_ClusterDBSCAN` (`minpoints=1`): pixels within `CLUSTER_EPS_KM` of each other chain into one fire. Clusters keep the id of the incident their existing pixels already belong to; when two fires grow together the lower id is kept and the other is marked `merged_into`. Distances are computed on `(lon·cos(lat), lat)` so `CLUSTER_EPS_KM` means the same at any latitude.

---

## Tests

```bash
cd backend
pip install -r requirements.txt pytest
pytest tests                       # unit tests only

# Integration tests need a throwaway PostGIS + pgvector DB (tables are truncated):
docker build -f ../db.Dockerfile -t situaid-testdb ..
docker run -d --rm --name situaid-test-db -e POSTGRES_USER=situaid \
  -e POSTGRES_PASSWORD=situaid -e POSTGRES_DB=situaid -p 55432:5432 situaid-testdb
SITUAID_TEST_DB=1 DATABASE_URL=postgresql://situaid:situaid@localhost:55432/situaid pytest tests
```

GitHub Actions runs the full suite (including the PostGIS tests) and a frontend build on every pull request and push to `main` — see [.github/workflows/ci.yml](.github/workflows/ci.yml).

---

## Google Earth Engine setup

Without GEE credentials the app runs normally but `detect_flood` returns an error message instead of a polygon.

1. Create a GCP project and enable the **Earth Engine API**
2. Register the project at https://earthengine.google.com/noncommercial/
3. Create a service account and download a JSON key:

```bash
gcloud iam service-accounts create situaid-gee \
  --display-name="situAID GEE SA" \
  --project=YOUR_PROJECT_ID

gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/earthengine.user"

gcloud iam service-accounts keys create gee-key.json \
  --iam-account=situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com
```

4. Register the service account at https://code.earthengine.google.com/ → Settings → Service Accounts
5. Set `GEE_SERVICE_ACCOUNT` and `GEE_KEY_JSON` in `.env`, and mount the key file in `docker-compose.yml`

---

## WorldPop population data (optional)

Without the COG, `population_exposure` returns `"people": null` with the buffer geometry still rendered.

1. Download the WorldPop Global 1 km aggregate (2020): https://www.worldpop.org/geodata/listing?id=75
2. Set `POP_COG_PATH=/data/pop.tif` in `.env`
3. Uncomment the volume mount in `docker-compose.yml`

---

## Flood detection algorithm

1. Pre-composite: median Sentinel-1 VV over [event_date − 40d, event_date − window_days]
2. Post-composite: median VV over [event_date, event_date + window_days]
3. Speckle filter: 50 m focal median on both composites
4. Flood mask: `post_dB < −16` AND `post_linear / pre_linear < 0.75`
5. Exclude permanent water: JRC Global Surface Water occurrence > 50 %
6. Exclude steep terrain: SRTM slope > 5°
7. Vectorize at 100 m scale → union → simplify 200 m → upsert to PostGIS

---

## Architecture

```
NASA FIRMS ──► ingest.py ──► PostGIS ──► GET /events ──► fire map layer
                (30 min)         │
                                 ├──► clustering.py ──► fire_incidents ──► GET /incidents
                                 ├──► embed_new_events (pgvector RAG)
                                 └──► alert dispatcher ──► Telegram

POST /chat
    │
LLM agent (Claude or Gemini, llm.py)
    │
    ├── geocode            Nominatim
    ├── search_events      PostGIS ST_Intersects
    ├── search_context     pgvector cosine similarity
    ├── population_exposure WorldPop COG raster
    └── detect_flood       Google Earth Engine Sentinel-1 SAR
                                 │
                           flood polygon ──► PostGIS + map layer
```

---

## Project structure

```
situAID/
├── docker-compose.yml
├── db.Dockerfile          # PostGIS + pgvector
├── .env.example
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py            # FastAPI app + all endpoints
│   ├── db.py              # ORM models + init_db (extensions, tables)
│   ├── gee.py             # Earth Engine init / ready / require
│   ├── ingest.py          # FIRMS CSV fetcher + upsert
│   ├── scheduler.py       # APScheduler: ingest → cluster → embed → dispatch
│   ├── clustering.py      # Group FIRMS pixels into stable fire incidents
│   ├── hazard_feeds.py    # USGS + GDACS ingest (earthquakes, cyclones, floods, volcanoes, droughts, wildfires)
│   ├── hazards.py         # Shared multi-hazard query (API, stats, agent)
│   ├── rag.py             # sentence-transformers + pgvector store/search
│   ├── llm.py             # AI provider layer: Anthropic Claude or Google Gemini
│   ├── agent/
│   │   ├── tools.py       # geocode, search_events, population_exposure, detect_flood, search_context
│   │   └── agent.py       # Tool-calling loop (provider-agnostic)
│   └── alerts/
│       ├── telegram.py    # Telegram Bot API sender
│       └── dispatcher.py  # Qualify events → briefing → send → record
└── frontend/
    └── src/App.jsx        # Map + Chat/Alerts tab panel
```

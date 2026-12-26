# situAID

[![CI](https://github.com/Qandeel-01/situAID/actions/workflows/ci.yml/badge.svg)](https://github.com/Qandeel-01/situAID/actions/workflows/ci.yml)

Real-time geospatial hazard monitoring you can **chat with**.

NASA FIRMS satellite fire detections flow into PostGIS every 30 minutes. An LLM agent answers natural-language questions, maps on-demand Sentinel-1 SAR flood extents via Google Earth Engine, estimates population exposure, and sends proactive Telegram alerts when new high-severity events are detected. A vector RAG store (pgvector) gives the agent memory of past events.

---

## Features

- **Live fire map** — VIIRS/MODIS detections coloured by fire radiative power, auto-refreshed every 5 minutes
- **LLM agent** — ask questions in plain English; the agent geocodes, queries the database, and renders results on the map
- **Flood detection** — on-demand Sentinel-1 SAR change detection via Google Earth Engine; flood polygons stored in PostGIS and rendered as a toggleable map layer
- **Population exposure** — WorldPop 1 km raster sampled inside a configurable circular buffer
- **Fire clustering** — FIRMS pixels are grouped into fire incidents (PostGIS `ST_ClusterDBSCAN`) with ids that stay stable across ingest cycles, so the agent and alerts reason about fires, not satellite pixels
- **Proactive alerts** — one Claude Haiku briefing per qualifying fire incident or flood, sent to a Telegram channel; never repeated for the same fire, retried if Telegram fails
- **RAG memory** — `all-MiniLM-L6-v2` embeddings stored in pgvector; the agent retrieves historical context with cosine similarity search
- **Document ingestion** — `POST /docs` stores any free-text field report in the vector store

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Docker Desktop (with Compose) | Engine must be running |
| [NASA FIRMS MAP key](https://firms.modaps.eosdis.nasa.gov/usfs/api/area/) | Free, instant |
| [Anthropic API key](https://console.anthropic.com/) | Powers the agent + alert briefings |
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
| `GET /incidents` | GeoJSON of fire incidents (one polygon per fire) — `?hours=48&bbox=w,s,e,n&min_frp=0` |
| `POST /ingest` | Run the full pipeline now (FIRMS fetch → clustering → embed → alerts); `409` if a run is already in progress |
| `POST /chat` | LLM agent — `{"message": "...", "history": [...]}` |
| `POST /detect/flood` | Direct flood detection — `{"bbox":[w,s,e,n], "event_date":"YYYY-MM-DD"}` |
| `POST /docs` | Store a free-text document in the RAG vector store |
| `GET /alerts` | Recent alert feed — `?limit=50` |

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
LLM agent (Claude Sonnet)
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
│   ├── rag.py             # sentence-transformers + pgvector store/search
│   ├── agent/
│   │   ├── tools.py       # geocode, search_events, population_exposure, detect_flood, search_context
│   │   └── agent.py       # Anthropic tool-calling loop
│   └── alerts/
│       ├── telegram.py    # Telegram Bot API sender
│       └── dispatcher.py  # Qualify events → briefing → send → record
└── frontend/
    └── src/App.jsx        # Map + Chat/Alerts tab panel
```

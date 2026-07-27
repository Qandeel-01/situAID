# situAID

Real-time geospatial hazard monitoring you can **chat with**.

NASA FIRMS satellite fire detections flow into PostGIS every 30 minutes. An LLM agent answers natural-language questions, maps on-demand Sentinel-1 SAR flood extents via Google Earth Engine, estimates population exposure, and sends proactive Telegram alerts when new high-severity events are detected. A vector RAG store (pgvector) gives the agent memory of past events.

---

## Features

- **Live fire map** — VIIRS/MODIS detections coloured by fire radiative power, auto-refreshed every 5 minutes
- **LLM agent** — ask questions in plain English; the agent geocodes, queries the database, and renders results on the map
- **Flood detection** — on-demand Sentinel-1 SAR change detection via Google Earth Engine; flood polygons stored in PostGIS and rendered as a toggleable map layer
- **Population exposure** — WorldPop 1 km raster sampled inside a configurable circular buffer
- **Proactive alerts** — qualifying events trigger a Claude Haiku briefing sent to a Telegram channel; duplicate-safe via a UNIQUE constraint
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
| `GET /health` | Liveness check — returns `{"status":"ok","gee":bool}` |
| `GET /events` | GeoJSON of stored events — `?hazard=fire&hours=48&bbox=w,s,e,n` |
| `POST /ingest` | Manually trigger a FIRMS fire fetch |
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

Alerts fire automatically after each ingest cycle for events that exceed `ALERT_FRP_MIN` (fire) or `ALERT_FLOOD_KM2_MIN` (flood). The `alerts` table enforces `UNIQUE(event_id, channel)` so no event is alerted twice.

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
│   ├── scheduler.py       # APScheduler: ingest → embed → dispatch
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

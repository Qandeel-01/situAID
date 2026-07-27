# situAID

Real-time geospatial monitoring you can **chat with**. NASA FIRMS fire detections flow into
PostGIS; an LLM agent with geospatial tools answers natural-language questions and maps
on-demand Sentinel-1 SAR flood extents via Google Earth Engine.

---

## Quick start

### Prerequisites
- Docker Desktop (with Compose)
- NASA FIRMS MAP key — free at https://firms.modaps.eosdis.nasa.gov/usfs/api/area/
- Anthropic API key — https://console.anthropic.com/
- (Optional) Google Earth Engine service account for flood detection

### 1. Configure

```bash
cp .env.example .env
# Fill in FIRMS_MAP_KEY, ANTHROPIC_API_KEY, and (optionally) GEE vars
```

### 2. Run

```bash
docker compose up --build
```

| Service  | URL |
|----------|-----|
| Map + Chat UI | http://localhost:5173 |
| API docs      | http://localhost:8000/docs |
| Health check  | http://localhost:8000/health |

---

## Chat examples

```
Any fires near Chakwal in the last 48 hours, and how many people are within 5 km?
Map the flooding around Nowshera at the end of August 2025.
What's burning near Kelowna today?
```

The agent geocodes locations, queries the events database, and optionally runs on-demand
Sentinel-1 SAR flood detection — then updates the map with fire markers and/or flood polygons.

---

## API endpoints

| Endpoint | Description |
|---|---|
| `GET /health` | Liveness + GEE status |
| `GET /events?hazard=fire&hours=48&bbox=w,s,e,n` | GeoJSON of stored events |
| `POST /ingest` | Trigger FIRMS fire fetch |
| `POST /chat` | LLM agent — `{message, history?}` |
| `POST /detect/flood` | Direct flood detection — `{bbox, event_date, window_days?}` |

### Test flood detection directly

```bash
curl -s -X POST http://localhost:8000/detect/flood \
  -H "Content-Type: application/json" \
  -d '{"bbox":[71.8,33.8,72.4,34.2], "event_date":"2025-08-28"}' \
  | python -m json.tool
```

### Test the chat endpoint

```bash
curl -s -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"Map the flooding around Nowshera at the end of August 2025."}' \
  | python -m json.tool
```

---

## Google Earth Engine setup (Phase 3 — flood detection)

Without GEE credentials, the app runs normally but `detect_flood` returns an error message.

### Step 1 — Create a Google Cloud project and enable Earth Engine

1. Go to https://console.cloud.google.com/ and create a new project.
2. Enable the **Earth Engine API**:
   `APIs & Services → Library → search "Earth Engine" → Enable`

### Step 2 — Register the project with Earth Engine

Go to https://earthengine.google.com/noncommercial/ (or commercial), sign up, and link your
Cloud project. Earth Engine access usually takes a few minutes to be approved.

### Step 3 — Create a service account

```bash
# In Cloud Shell or with gcloud installed locally:
gcloud iam service-accounts create situaid-gee \
  --display-name="situAID Earth Engine SA" \
  --project=YOUR_PROJECT_ID

# Grant Earth Engine User role
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/earthengine.user"
```

### Step 4 — Download the key JSON

```bash
gcloud iam service-accounts keys create gee-key.json \
  --iam-account=situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com
```

Place the file somewhere on the host, e.g. `~/.secrets/gee-key.json`.

### Step 5 — Register the service account with Earth Engine

Go to https://code.earthengine.google.com/ → Settings → Service Accounts → add
`situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com`.

### Step 6 — Configure `.env` and `docker-compose.yml`

In `.env`:
```env
GEE_SERVICE_ACCOUNT=situaid-gee@YOUR_PROJECT_ID.iam.gserviceaccount.com
GEE_KEY_JSON=/secrets/gee-key.json
```

In `docker-compose.yml`, uncomment the backend volume mount:
```yaml
backend:
  volumes:
    - ~/.secrets/gee-key.json:/secrets/gee-key.json:ro
```

Restart: `docker compose up --build`. `/health` will return `"gee": true` when ready.

---

## WorldPop population data (optional)

Without the COG, `population_exposure` still works but returns `people: null`.

1. Download the WorldPop Global 1 km aggregate (2020):
   https://www.worldpop.org/geodata/listing?id=75
   File: `ppp_2020_1km_Aggregated.tif` (~700 MB)

2. Set `POP_COG_PATH=/data/pop.tif` in `.env`.

3. Uncomment in `docker-compose.yml`:
   ```yaml
   volumes:
     - /path/to/ppp_2020_1km_Aggregated.tif:/data/pop.tif:ro
   ```

---

## Architecture

```
NASA FIRMS ──► ingest.py ──► PostGIS ──► GET /events ──► map (fire layer)
                 (30 min)
                                          POST /chat
                                               │
                                     LLM agent (Claude)
                                               │
                        geocode · search_events · population_exposure · detect_flood
                                               │
                                   ┌───────────┴──────────────┐
                                   │                          │
                               PostGIS                  Google Earth Engine
                           (fire centroids)           Sentinel-1 SAR flood mask
                                   │                          │
                                   └───────────┬──────────────┘
                                           {answer, map_layers}
                                               │
                                      frontend (map + chat)
```

### Flood detection algorithm

1. Pre-composite: median Sentinel-1 VV over [event_date − 40d, event_date − window_days]
2. Post-composite: median VV over [event_date, event_date + window_days]
3. Speckle filter: 50 m focal median on both composites
4. Flood mask: `post_dB < −16` AND `post_linear / pre_linear < 0.75`
5. Exclude permanent water: JRC Global Surface Water occurrence > 50 %
6. Exclude steep terrain: SRTM slope > 5°
7. Vectorize at 100 m scale → union → simplify (200 m) → upsert to PostGIS

---

## Project structure

```
situAID/
├── docker-compose.yml
├── .env / .env.example
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py           # FastAPI: /health /events /ingest /chat /detect/flood
│   ├── db.py             # SQLAlchemy + GeoAlchemy2 (Geometry, not Point)
│   ├── gee.py            # Earth Engine init + ready() / require()
│   ├── ingest.py         # FIRMS CSV fetcher + upsert
│   ├── scheduler.py      # APScheduler 30-min job
│   └── agent/
│       ├── tools.py      # geocode, search_events, population_exposure, detect_flood
│       └── agent.py      # Anthropic tool-calling loop
└── frontend/
    └── src/App.jsx       # Map + chat, flood polygon layer, independent toggles
```

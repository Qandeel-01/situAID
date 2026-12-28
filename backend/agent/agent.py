"""
LLM tool-calling agent (Anthropic Claude or Google Gemini, see llm.py).

run_agent(message, history) → {answer: str, map_layers: list}
"""
import logging
from datetime import datetime, timezone

import llm
from agent.tools import (
    TOOL_SCHEMAS,
    detect_flood,
    geocode,
    disaster_impact,
    population_exposure,
    search_context,
    search_hazards,
    history_search,
    compare_to_normal,
    search_events,
)

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are situAID, a multi-hazard situational awareness assistant for humanitarian \
coordinators, with access to:
- Current disasters of all types: earthquakes (USGS), tropical cyclones, floods, volcanoes, \
droughts and wildfires (GDACS, with Green/Orange/Red alert levels that reflect population exposure)
- Live satellite fire detection data (FIRMS VIIRS/MODIS)
- On-demand Sentinel-1 SAR flood mapping (Google Earth Engine)
- Impact of each disaster: people in its impact zone (WorldPop) and facilities (OpenStreetMap)

Use tools to answer questions about hazards, locations, and population risk. Guidelines:
- Always geocode a named place before searching or detecting in it.
- For questions about disasters in general, or earthquakes, cyclones, floods, volcanoes or \
droughts: use search_hazards (omit bbox for worldwide questions such as "what's happening now"). \
Lead with Orange/Red alerts, give magnitude/wind/area, country and date, and mention tsunami flags.
- For detailed satellite fire questions near a place, use search_events with hazard 'fire'.
- For the past, trends, records or comparisons ("since 2010", "last 10 years", "worst ever"): \
use history_search (pass country names directly; geocode only for areas smaller than a country). \
State the period covered and that earthquakes are counted from M5.
- For "is this normal / unusual / worse than usual": use compare_to_normal and give the current \
count, the multi-year average and the verdict.
- For fires: report the number of distinct fires (fire_count) — not raw satellite detections — \
plus the strongest fire (max FRP in MW, number of detections) and its cardinal direction from the location.
- For floods: call detect_flood with the geocoded bbox and the best date from the user's phrasing \
(e.g. "end of August 2025" → "2025-08-28"). This takes ~60 seconds — do not apologise for delay.
- For people or facilities affected by a disaster ("how many people", "which hospitals", \
"most affected"): find it with search_hazards, then call disaster_impact with its id. Say these are \
people living in the impact zone (exposed), not casualties; name the zone (e.g. strong shaking VI+), \
give the top countries, facility counts and a few hospital names, and repeat any upper-bound note.
- For population exposure around a point: state the estimate clearly; note if data is unavailable.
- If no events are found or flood area is zero, say so directly.
- For historical questions or past events: call search_context first to retrieve stored context.
- Be concise: 2–4 sentences. No preamble."""

MAX_TOOL_ITERATIONS = 10  # flood may need geocode + detect + optional search = 3 tools


def _execute_tool(name: str, args: dict, map_layers: list):
    """
    Dispatch a tool call by name. Side-effect: appends GeoJSON to map_layers.
    Returns the compact value the LLM sees (no raw geometry blobs).
    """
    if name == "geocode":
        return geocode(**args)

    if name == "search_events":
        result = search_events(**args)
        geojson = result.pop("_geojson", None)
        if geojson and geojson.get("features"):
            map_layers.append({
                "name": (
                    f"Fires · {result.get('fire_count', result['count'])} fires, "
                    f"{result['count']} detections ({result['hours']}h)"
                ),
                "geojson": geojson,
                "style": {"type": "fire"},
            })
        return result

    if name == "search_hazards":
        result = search_hazards(**args)
        geojson = result.pop("_geojson", None)
        if geojson and geojson.get("features"):
            kinds = ", ".join(f"{n} {k}" for k, n in result["counts_by_type"].items())
            map_layers.append({
                "name": f"Disasters · {kinds}",
                "geojson": geojson,
                "style": {"type": "hazard"},
            })
        return result

    if name == "history_search":
        return history_search(**args)

    if name == "compare_to_normal":
        return compare_to_normal(**args)

    if name == "disaster_impact":
        result = disaster_impact(**args)
        geojson = result.pop("_geojson", None)
        if geojson and geojson["features"]:
            map_layers.append({"name": f"Impact zone · {result.get('title', '')}"[:80],
                               "geojson": geojson, "style": {"type": "buffer"}})
        return result

    if name == "population_exposure":
        result = population_exposure(**args)
        buf_geom = result.get("geometry")
        if buf_geom:
            map_layers.append({
                "name": f"Population buffer · {args['radius_km']} km",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "geometry": buf_geom,
                        "properties": {
                            "people": result.get("people"),
                            "radius_km": args["radius_km"],
                        },
                    }],
                },
                "style": {"type": "buffer"},
            })
        return {k: v for k, v in result.items() if k != "geometry"}

    if name == "search_context":
        return search_context(**args)

    if name == "detect_flood":
        result = detect_flood(**args)
        geom = result.get("geometry")
        area_km2 = result.get("area_km2", 0)
        if geom and area_km2 > 0:
            map_layers.append({
                "name": f"Flood extent · {area_km2} km²",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "geometry": geom,
                        "properties": {
                            "area_km2": area_km2,
                            "hazard": "flood",
                            "pre_date":  result.get("pre_date"),
                            "post_date": result.get("post_date"),
                        },
                    }],
                },
                "style": {"type": "flood"},
            })
        # Never send the raw geometry to the LLM
        return {k: v for k, v in result.items() if k != "geometry"}

    raise ValueError(f"Unknown tool: {name}")


def run_agent(message: str, history: list[dict] | None = None) -> dict:
    """
    Run the tool-calling loop until the model produces a final text answer.
    Works with any provider in llm.py (Anthropic or Gemini).
    Returns {"answer": str, "map_layers": list}.
    All tool errors are fed back to the model as errors — never a 500.
    """
    map_layers: list = []
    try:
        # The model doesn't know today's date; without it "since 2015" or "last year" drift
        today = datetime.now(timezone.utc).strftime("%A %d %B %Y")
        prompt = f"{SYSTEM_PROMPT}\nToday is {today} (UTC). Unless the user gives an end date, \
ranges run up to today: leave end_date out.\n"
        session = llm.get_provider().session(prompt, TOOL_SCHEMAS, history or [])
    except llm.LLMError as exc:
        return {"answer": str(exc), "map_layers": []}
    session.add_user(message)

    for _ in range(MAX_TOOL_ITERATIONS):
        try:
            turn = session.step()
        except llm.LLMError as exc:
            return {"answer": str(exc), "map_layers": map_layers}

        if not turn.tool_calls:
            return {"answer": turn.text.strip() or "No answer generated.", "map_layers": map_layers}

        results = []
        for call in turn.tool_calls:
            try:
                result = _execute_tool(call.name, call.input, map_layers)
                log.info("tool %s → %s", call.name, str(result)[:200])
                results.append((call, result, False))
            except Exception as exc:
                log.warning("tool %s failed: %s", call.name, exc)
                results.append((call, f"Tool error: {exc}", True))
        session.add_tool_results(results)

    return {
        "answer": "Analysis could not be completed within the allowed steps. Please try a more specific question.",
        "map_layers": map_layers,
    }

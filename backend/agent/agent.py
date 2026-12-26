"""
LLM tool-calling agent (Anthropic Claude).

run_agent(message, history) → {answer: str, map_layers: list}
"""
import json
import logging
import os

import anthropic

from agent.tools import (
    TOOL_SCHEMAS,
    detect_flood,
    geocode,
    population_exposure,
    search_context,
    search_events,
)

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are GeoSentinel, a geospatial monitoring assistant with access to:
- Live satellite fire detection data (FIRMS VIIRS/MODIS)
- On-demand Sentinel-1 SAR flood mapping (Google Earth Engine)
- WorldPop population exposure estimates

Use tools to answer questions about hazards, locations, and population risk. Guidelines:
- Always geocode a named place before searching or detecting in it.
- For fires: report the number of distinct fires (fire_count) — not raw satellite detections — \
plus the strongest fire (max FRP in MW, number of detections) and its cardinal direction from the location.
- For floods: call detect_flood with the geocoded bbox and the best date from the user's phrasing \
(e.g. "end of August 2025" → "2025-08-28"). This takes ~60 seconds — do not apologise for delay.
- For population exposure: state the estimate clearly; note if data is unavailable.
- If no events are found or flood area is zero, say so directly.
- For historical questions or past events: call search_context first to retrieve stored context.
- Be concise: 2–4 sentences. No preamble."""

MODEL = "claude-sonnet-4-6"
MAX_TOOL_ITERATIONS = 10  # flood may need geocode + detect + optional search = 3 tools


def _block_to_dict(block) -> dict:
    """Convert Anthropic SDK content block objects → plain dicts for the messages list."""
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return {"type": block.type}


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
    Returns {"answer": str, "map_layers": list}.
    All tool errors are caught and fed back as tool_result errors — never a 500.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return {
            "answer": "ANTHROPIC_API_KEY is not configured. Add it to your .env file.",
            "map_layers": [],
        }

    client = anthropic.Anthropic(api_key=api_key)
    map_layers: list = []

    messages: list[dict] = []
    for h in (history or []):
        role = h.get("role")
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": str(h.get("content", ""))})
    messages.append({"role": "user", "content": message})

    for _ in range(MAX_TOOL_ITERATIONS):
        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=1024,
                system=SYSTEM_PROMPT,
                tools=TOOL_SCHEMAS,
                messages=messages,
            )
        except anthropic.APIError as exc:
            log.error("Anthropic API error: %s", exc)
            return {"answer": f"LLM API error: {exc}", "map_layers": map_layers}

        if response.stop_reason == "end_turn":
            answer = next(
                (b.text for b in response.content if b.type == "text"),
                "No answer generated.",
            )
            return {"answer": answer, "map_layers": map_layers}

        if response.stop_reason != "tool_use":
            break

        tool_uses = [b for b in response.content if b.type == "tool_use"]

        messages.append({
            "role": "assistant",
            "content": [_block_to_dict(b) for b in response.content],
        })

        tool_results = []
        for tu in tool_uses:
            try:
                result = _execute_tool(tu.name, tu.input, map_layers)
                log.info("tool %s → %s", tu.name, str(result)[:200])
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": json.dumps(result, default=str),
                })
            except Exception as exc:
                log.warning("tool %s failed: %s", tu.name, exc)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "is_error": True,
                    "content": f"Tool error: {exc}",
                })

        messages.append({"role": "user", "content": tool_results})

    return {
        "answer": "Analysis could not be completed within the allowed steps. Please try a more specific question.",
        "map_layers": map_layers,
    }

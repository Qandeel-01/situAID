import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Map, { Layer, NavigationControl, Popup, Source } from "react-map-gl/maplibre";
import "maplibre-gl/dist/maplibre-gl.css";
import { ALERT_META, HazardPopup, alertMeta } from "../hazards.jsx";
import { ICON_PATHS } from "../ui/icons.jsx";
import { ImpactPanel } from "../impact.jsx";

export const DARK_STYLE = "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json";
export const TERRARIUM = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png";
const ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const ALERT_RANK = { red: 3, orange: 2, green: 1 };

// ── Map symbols: drawn once per (hazard, alert) on a canvas from the icon paths ─

function drawSymbol(hazard, level) {
  const S = 64;                              // 32 px at pixelRatio 2
  const c = document.createElement("canvas");
  c.width = c.height = S;
  const g = c.getContext("2d");
  const color = alertMeta(level).color;
  g.beginPath();
  g.arc(S / 2, S / 2, 26, 0, Math.PI * 2);
  g.fillStyle = "rgba(8,11,13,0.92)";
  g.fill();
  g.lineWidth = 4;
  g.strokeStyle = color;
  g.stroke();
  g.save();
  g.translate(S / 2 - 15, S / 2 - 15);
  g.scale(30 / 24, 30 / 24);
  g.lineWidth = 1.7;
  g.lineCap = "round";
  g.lineJoin = "round";
  g.strokeStyle = "#f2f5f4";
  g.stroke(new Path2D(ICON_PATHS[hazard] || ICON_PATHS.target));
  g.restore();
  return g.getImageData(0, 0, S, S);
}

function addMissingImage(map, id) {
  const m = /^hz-(\w+)-(\w+)$/.exec(id);
  if (m && !map.hasImage(id)) map.addImage(id, drawSymbol(m[1], m[2]), { pixelRatio: 2 });
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function bboxOf(features) {
  let w = 180, s = 90, e = -180, n = -90;
  const walk = (c) => {
    if (typeof c[0] === "number") {
      w = Math.min(w, c[0]); e = Math.max(e, c[0]); s = Math.min(s, c[1]); n = Math.max(n, c[1]);
    } else c.forEach(walk);
  };
  features.forEach((f) => f.geometry && walk(f.geometry.coordinates));
  return w <= e ? [[w, s], [e, n]] : null;
}

const alertColorExpr = ["match", ["get", "alert_level"],
  "red", ALERT_META.red.color, "orange", ALERT_META.orange.color, "green", ALERT_META.green.color, ALERT_META.none.color];

// ── Component ─────────────────────────────────────────────────────────────────

export default function LiveMap({
  hazards, hazardVisible, fireTiles, showFires, agentLayers, flyTarget, basemap, terrain3d, onSimulate,
}) {
  const mapRef = useRef(null);
  const [popup, setPopup] = useState(null);
  const [zone, setZone] = useState(null);      // impact zone of the open popup's event
  const zoneFc = useMemo(() => ({ type: "FeatureCollection",
    features: zone ? [{ type: "Feature", geometry: zone, properties: {} }] : [] }), [zone]);
  const [cursor, setCursor] = useState("");

  // Set up as soon as the map exists: symbol layers ask for their images before the
  // map's "load" event, so the image handler can't wait for it.
  useEffect(() => {
    let done = false;
    const setup = (map) => {
      if (import.meta.env.DEV) window.__map = map;
      map.on("styleimagemissing", (ev) => addMissingImage(map, ev.id));
      const onStyle = () => {
        for (const h of Object.keys(ICON_PATHS).slice(0, 6)) {
          for (const lvl of ["red", "orange", "green", "none"]) addMissingImage(map, `hz-${h}-${lvl}`);
        }
        try { map.setProjection({ type: "globe" }); } catch { /* older engine: stays flat */ }
        try {
          map.setSky({
            "sky-color": "#1d4170", "horizon-color": "#9bafd0", "fog-color": "#0f2747",
            "sky-horizon-blend": 0.6, "horizon-fog-blend": 0.7, "fog-ground-blend": 0.4,
            "atmosphere-blend": ["interpolate", ["linear"], ["zoom"], 0, 1, 6, 0.6, 9, 0],
          });
        } catch { /* sky not supported */ }
        // Black sea, slightly lifted land: the relief reads as the subject
        const paint = [["background", "background-color", "#2b4c74"], ["water", "fill-color", "#0c2242"],
                       ["landcover", "fill-opacity", 0.06]];
        for (const [id, prop, v] of paint) if (map.getLayer(id)) map.setPaintProperty(id, prop, v);
      };
      if (map.isStyleLoaded()) onStyle();
      map.on("style.load", onStyle);
    };
    const id = setInterval(() => {
      const m = mapRef.current?.getMap();
      if (m && !done) { done = true; clearInterval(id); setup(m); }
    }, 50);
    return () => clearInterval(id);
  }, []);

  // Data sources
  const visible = useMemo(() => hazards.filter((f) => hazardVisible[f.properties.hazard]), [hazards, hazardVisible]);
  const points = useMemo(() => ({
    type: "FeatureCollection",
    features: visible.map((f) => {
      const { footprint, ...p } = f.properties;
      const level = p.alert_level || "none";
      return { type: "Feature", geometry: f.geometry,
               properties: { ...p, icon: `hz-${p.hazard}-${level}`, rank: ALERT_RANK[level] || 0 } };
    }),
  }), [visible]);
  const footprints = useMemo(() => ({
    type: "FeatureCollection",
    features: visible.filter((f) => f.properties.footprint)
      .map((f) => ({ type: "Feature", geometry: f.properties.footprint,
                     properties: { alert_level: f.properties.alert_level || "none" } })),
  }), [visible]);

  // Pulse the halo under Orange/Red events
  useEffect(() => {
    let raf, t0 = performance.now();
    const tick = (t) => {
      const map = mapRef.current?.getMap();
      if (map?.getLayer("hazard-halo")) {
        const k = ((t - t0) / 1800) % 1;
        map.setPaintProperty("hazard-halo", "circle-radius", 14 + 22 * k);
        map.setPaintProperty("hazard-halo", "circle-opacity", 0.45 * (1 - k));
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, []);

  useEffect(() => {
    if (!flyTarget) return;
    mapRef.current?.flyTo({ center: [flyTarget.lon, flyTarget.lat], zoom: flyTarget.zoom || 8,
                            pitch: 45, duration: 2200, essential: true });
  }, [flyTarget]);

  useEffect(() => {
    const all = agentLayers.flatMap((l) => l.geojson?.features ?? []);
    const b = all.length && bboxOf(all);
    if (b) mapRef.current?.fitBounds(b, { padding: 90, maxZoom: 10, duration: 1600 });
  }, [agentLayers]);

  const interactive = ["hazard-icons", "fire-points", ...agentLayers.map((_, i) => `agent-${i}-pt`)];
  const onClick = useCallback((e) => {
    const f = e.features?.[0];
    if (!f) { setPopup(null); return; }
    const [lon, lat] = f.geometry.type === "Point" ? f.geometry.coordinates : [e.lngLat.lng, e.lngLat.lat];
    setPopup({ lon, lat, layer: f.layer.id, p: f.properties });
    // The popup (with its impact panel) opens above the point: make room below the headline card
    const m = mapRef.current;
    const want = Math.min(680, (m?.getContainer().clientHeight ?? 0) - 80);
    if (m && e.point.y < want) m.panBy([0, e.point.y - want], { duration: 600 });
  }, []);

  return (
    <Map
      ref={mapRef}
      initialViewState={{ longitude: 52, latitude: 24, zoom: 2.15,
                          padding: { top: 120, bottom: 60, left: 260, right: window.innerWidth > 1280 ? 400 : 0 } }}
      mapStyle={DARK_STYLE}
      onError={(e) => console.error("map error:", e?.error?.message || e)}
      interactiveLayerIds={interactive}
      onClick={onClick}
      onMouseEnter={() => setCursor("pointer")}
      onMouseLeave={() => setCursor("")}
      cursor={cursor}
      terrain={terrain3d ? { source: "dem-terrain", exaggeration: 1.5 } : undefined}
      maxPitch={75}
      attributionControl={{ compact: true }}
      style={{ position: "absolute", inset: 0 }}
    >
      <NavigationControl position="bottom-right" visualizePitch />

      {/* Terrain: teal hillshade like a relief print; separate DEM for 3D */}
      <Source id="dem" type="raster-dem" tiles={[TERRARIUM]} encoding="terrarium" tileSize={256} maxzoom={13}>
        <Layer id="hillshade" type="hillshade" beforeId="waterway"
               paint={{ "hillshade-shadow-color": "#071739", "hillshade-highlight-color": "#cdd5db",
                        "hillshade-accent-color": "#4b6382",
                        "hillshade-exaggeration": ["interpolate", ["linear"], ["zoom"], 0, 0.95, 5, 0.7, 10, 0.5],
                        "hillshade-illumination-direction": 315 }} />
      </Source>
      <Source id="dem-terrain" type="raster-dem" tiles={[TERRARIUM]} encoding="terrarium" tileSize={256} maxzoom={13} />
      <Source id="satellite" type="raster" tiles={[ESRI]} tileSize={256} maxzoom={19}
              attribution="Imagery © Esri">
        <Layer id="satellite" type="raster" beforeId="waterway"
               layout={{ visibility: basemap === "satellite" ? "visible" : "none" }}
               paint={{ "raster-brightness-max": 0.75, "raster-saturation": -0.25 }} />
      </Source>

      {/* Impact zone of the event whose popup is open */}
      <Source id="impact-zone" type="geojson" data={zoneFc}>
        <Layer id="impact-zone-fill" type="fill" beforeId="waterway_label"
               paint={{ "fill-color": "#e3c39d", "fill-opacity": 0.12 }} />
        <Layer id="impact-zone-line" type="line"
               paint={{ "line-color": "#e3c39d", "line-width": 1.6, "line-dasharray": [2, 1.5], "line-opacity": 0.9 }} />
      </Source>

      {/* FIRMS fires, worldwide, as vector tiles: below zoom 6 each point is a grid cell
          (n = detections in it), from zoom 6 one point per detection */}
      <Source id="fires" type="vector" tiles={[fireTiles]} minzoom={0} maxzoom={12}>
        <Layer id="fire-heat" type="heatmap" source-layer="fires" maxzoom={7.5} beforeId="waterway_label"
               layout={{ visibility: showFires ? "visible" : "none" }}
               paint={{
                 "heatmap-weight": ["*",
                   ["interpolate", ["linear"], ["coalesce", ["get", "frp"], 5], 0, 0.2, 50, 0.7, 300, 1],
                   ["interpolate", ["linear"], ["coalesce", ["get", "n"], 1], 1, 1, 20, 2.5, 200, 5]],
                 "heatmap-intensity": ["interpolate", ["linear"], ["zoom"], 0, 0.8, 9, 2.2],
                 "heatmap-radius": ["interpolate", ["linear"], ["zoom"], 0, 6, 6, 18, 9, 26],
                 "heatmap-opacity": ["interpolate", ["linear"], ["zoom"], 5, 0.95, 7.5, 0],
                 "heatmap-color": ["interpolate", ["linear"], ["heatmap-density"],
                   0, "rgba(0,0,0,0)", 0.15, "rgba(120,30,8,0.55)", 0.4, "#c2410c",
                   0.7, "#ff8a3d", 1, "#ffe0a3"],
               }} />
        <Layer id="fire-glow" type="circle" source-layer="fires" minzoom={6} beforeId="waterway_label"
               layout={{ visibility: showFires ? "visible" : "none" }}
               paint={{ "circle-radius": ["interpolate", ["linear"], ["zoom"], 6, 4, 12, 14],
                        "circle-color": "#ff7a29", "circle-blur": 1,
                        "circle-opacity": ["interpolate", ["linear"], ["zoom"], 6, 0, 7, 0.28] }} />
        <Layer id="fire-points" type="circle" source-layer="fires" minzoom={6}
               layout={{ visibility: showFires ? "visible" : "none" }}
               paint={{
                 "circle-radius": ["interpolate", ["linear"], ["zoom"], 6, 2, 12, 5],
                 "circle-color": ["step", ["coalesce", ["get", "frp"], 0], "#ffd27a", 10, "#ffa94d", 50, "#ff6a1f", 150, "#e02f0b"],
                 "circle-stroke-color": "#1a0a04", "circle-stroke-width": 0.6,
               }} />
      </Source>

      {/* Disaster footprints and symbols */}
      <Source id="footprints" type="geojson" data={footprints}>
        <Layer id="footprint-fill" type="fill" beforeId="waterway_label"
               paint={{ "fill-color": alertColorExpr, "fill-opacity": 0.1 }} />
        <Layer id="footprint-line" type="line" beforeId="waterway_label"
               paint={{ "line-color": alertColorExpr, "line-width": 1.2, "line-opacity": 0.8 }} />
      </Source>
      <Source id="hazards" type="geojson" data={points}>
        <Layer id="hazard-halo" type="circle" filter={[">=", ["get", "rank"], 2]}
               paint={{ "circle-color": alertColorExpr, "circle-radius": 20, "circle-opacity": 0.3,
                        "circle-pitch-alignment": "map" }} />
        <Layer id="hazard-icons" type="symbol"
               layout={{ "icon-image": ["get", "icon"], "icon-allow-overlap": true,
                         "icon-size": ["match", ["get", "rank"], 3, 1.05, 2, 0.95, 0.72],
                         "symbol-sort-key": ["-", 0, ["get", "rank"]] }} />
      </Source>

      {/* Layers the chat agent added */}
      {agentLayers.map((layer, i) => {
        const t = layer.style?.type;
        const color = t === "flood" ? "#4cb8ff" : t === "hazard" ? alertColorExpr : "#e3c39d";
        return (
          <Source key={`agent-${i}-${layer.name || ""}`} id={`agent-${i}`} type="geojson" data={layer.geojson}>
            <Layer id={`agent-${i}-fill`} type="fill" filter={["==", ["geometry-type"], "Polygon"]}
                   paint={{ "fill-color": color, "fill-opacity": t === "flood" ? 0.38 : 0.12 }} />
            <Layer id={`agent-${i}-line`} type="line" filter={["!=", ["geometry-type"], "Point"]}
                   paint={{ "line-color": color, "line-width": 1.6, ...(t ? {} : { "line-dasharray": [2, 2] }) }} />
            <Layer id={`agent-${i}-pt`} type="circle" filter={["==", ["geometry-type"], "Point"]}
                   paint={{ "circle-radius": 6, "circle-color": t === "hazard" ? alertColorExpr : "#ff8a3d",
                            "circle-stroke-color": "#fff", "circle-stroke-width": 1.2 }} />
          </Source>
        );
      })}

      {popup && (
        <Popup longitude={popup.lon} latitude={popup.lat} onClose={() => { setPopup(null); setZone(null); }} maxWidth="350px"
               closeOnClick={false} offset={16}>
          {popup.layer === "hazard-icons" ? (
            <HazardPopup key={popup.p.id} p={popup.p} onZone={setZone}
                         onSimulate={(p) => { setPopup(null); onSimulate(p, popup); }} />
          ) : popup.layer === "fire-points" ? (
            <div style={{ fontSize: 12.5, lineHeight: 1.55, minWidth: 260, maxWidth: 320 }}>
              <div className="eyebrow" style={{ color: "var(--fire)" }}>Satellite fire detection</div>
              <div style={{ fontWeight: 600, fontSize: 14, margin: "4px 0" }}>
                {popup.p.frp ? `${Number(popup.p.frp).toFixed(1)} MW` : "FRP n/a"}
              </div>
              <div style={{ color: "var(--text-2)" }}>
                {new Date(popup.p.detected_at).toLocaleString()} · {popup.p.source}
              </div>
              <button className="pill accent" style={{ marginTop: 10 }}
                      onClick={() => { setPopup(null); onSimulate({ hazard: "wildfire" }, popup); }}>
                Simulate spread
              </button>
              {popup.p.incident_id != null && (
                <ImpactPanel key={popup.p.incident_id} kind="fire" id={popup.p.incident_id} onZone={setZone} />
              )}
            </div>
          ) : (
            <div style={{ fontSize: 12.5 }}>{popup.p.title || popup.p.name || "Feature"}</div>
          )}
        </Popup>
      )}
    </Map>
  );
}

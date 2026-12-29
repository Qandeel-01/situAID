import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import DeckGL from "@deck.gl/react";
import { COORDINATE_SYSTEM, FlyToInterpolator, WebMercatorViewport } from "@deck.gl/core";
import { TileLayer } from "@deck.gl/geo-layers";
import { BitmapLayer, PathLayer, ScatterplotLayer, TextLayer } from "@deck.gl/layers";
import { Icon } from "../ui/icons.jsx";
import LayerStack from "./LayerStack.jsx";
import {
  FIRE_CSS, MMI_LABELS, MMI_WORDS, TERRAIN_CSS, THREATS, WATER_CSS, WAVE_CSS, WIND_CLASSES, fireColor,
  fmtDuration, fmtPop, mmiColor, mmiCss, prepare, stormAt, waterColor, waveColor, windClass, windColor,
} from "./simData.js";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";
// Esri's dark canvas needs no key (CARTO's raster tiles now do)
const DARK_TILES = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}";
const SAT_TILES = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const PLAY_SECONDS = 14;          // a whole run plays in this many seconds

const KINDS = {
  earthquake: { label: "Earthquake", icon: "earthquake", hint: "Shaking intensity and P/S waves" },
  wildfire: { label: "Wildfire", icon: "wildfire", hint: "Spread with real terrain and wind" },
  flood: { label: "Flood", icon: "flood", hint: "Which ground floods first" },
  cyclone: { label: "Cyclone", icon: "cyclone", hint: "A real storm's track and winds, or a what-if storm" },
  tsunami: { label: "Tsunami", icon: "tsunami", hint: "Wave travel time across the ocean and height on each coast" },
};
const hhmm = (h) => { const [a, b] = fmtDuration(h); return `${a}h${String(b).padStart(2, "0")}`; };
const fmtUtc = (iso, h) => new Date(new Date(iso).getTime() + h * 3600e3)
  .toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC" });
const DEFAULTS = {
  earthquake: { magnitude: 7.0, depth_km: 10 },
  wildfire: { hours: 24, fuel: "grass", weather: "forecast", wind_kmh: 35, wind_from_deg: 270, temp_c: 34, rh: 15 },
  flood: { max_rise_m: 6, half_km: 15 },
  cyclone: { mode: "storm", heading_deg: 330, speed_kmh: 15, wind_kmh: 200, hours: 48 },
  tsunami: { magnitude: 8.5, depth_km: 20, hours: 8 },
};
// A real storm needs no point; everything else does
const needsPoint = (k, p) => !(k === "cyclone" && p.mode === "storm");

function basemap(url) {
  return new TileLayer({
    id: `basemap-${url.includes("Imagery") ? "sat" : "dark"}`,
    data: url, minZoom: 0, maxZoom: 18, tileSize: 256,
    renderSubLayers: (props) => {
      const [[w, s], [e, n]] = props.tile.boundingBox;
      return new BitmapLayer(props, { data: null, image: props.data, bounds: [w, s, e, n],
                                      opacity: url.includes("Imagery") ? 0.75 : 0.9 });
    },
  });
}

/** An image layer covering the grid in lon/lat (basin-scale runs: continuous, no dot gaps). */
function gridImage(id, g, image, opacity = 1) {
  return new BitmapLayer({
    id, image, opacity, bounds: [g.west, Math.max(g.south, -85), g.east, Math.min(g.north, 85)],
    _imageCoordinateSystem: COORDINATE_SYSTEM.LNGLAT,
  });
}
function paint(nx, ny, fill) {
  const img = new ImageData(nx, ny);
  fill(img.data);
  return img;
}

function zoomFor(widthM, lat, px) {
  return Math.log2((px * 156543.03 * Math.cos((lat * Math.PI) / 180)) / widthM) - 0.35;
}

// ── Small UI pieces ───────────────────────────────────────────────────────────

function Slider({ label, value, min, max, step, onChange, fmt = (v) => v }) {
  return (
    <label style={{ display: "block", marginBottom: 12 }}>
      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12, color: "var(--text-2)", marginBottom: 2 }}>
        <span>{label}</span><span style={{ color: "var(--text)", fontVariantNumeric: "tabular-nums" }}>{fmt(value)}</span>
      </div>
      <input type="range" className="range" min={min} max={max} step={step} value={value}
             style={{ "--fill": `${((value - min) / (max - min)) * 100}%` }}
             onChange={(e) => onChange(Number(e.target.value))} />
    </label>
  );
}

function Segmented({ options, value, onChange, small }) {
  return (
    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
      {options.map(([v, l]) => (
        <button key={v} className={`pill ${value === v ? "active" : ""}`} style={small ? { height: 26, fontSize: 11.5 } : undefined}
                onClick={() => onChange(v)}>{l}</button>
      ))}
    </div>
  );
}

function BigStat({ value, unit, label }) {
  return (
    <div>
      <div className="big-number" style={{ fontSize: 38 }}>
        {value}{unit && <small>{unit}</small>}
      </div>
      <div className="eyebrow" style={{ marginTop: 6, color: "var(--text-2)" }}>{label}</div>
    </div>
  );
}

function Gradient({ stops, left, right, title }) {
  return (
    <div>
      <div className="eyebrow" style={{ marginBottom: 6 }}>{title}</div>
      <div style={{ height: 6, borderRadius: 3, background: `linear-gradient(to right, ${stops.join(",")})` }} />
      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: "var(--text-3)", marginTop: 4 }}>
        <span>{left}</span><span>{right}</span>
      </div>
    </div>
  );
}

// ── View ──────────────────────────────────────────────────────────────────────

export default function SimulateView({ request }) {
  const [kind, setKind] = useState(request?.kind || "earthquake");
  const [params, setParams] = useState(() => ({ ...DEFAULTS[request?.kind || "earthquake"], ...(request?.params || {}) }));
  const [point, setPoint] = useState(request?.params?.lat != null ? { lat: request.params.lat, lon: request.params.lon } : null);
  const [picking, setPicking] = useState(false);
  const [scenarios, setScenarios] = useState([]);
  const [result, setResult] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [t, setT] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [mode, setMode] = useState("3d");
  const [tiles, setTiles] = useState("dark");
  const [viewState, setViewState] = useState({ longitude: 20, latitude: 25, zoom: 1.6, pitch: 0, bearing: 0 });
  const containerRef = useRef(null);

  useEffect(() => {
    fetch(`${API}/simulate/scenarios`).then((r) => r.json()).then((d) => setScenarios(d.scenarios || [])).catch(() => {});
  }, []);

  const run = useCallback(async (k = kind, p = params, pt = point) => {
    if (k === "cyclone" && p.mode === "storm" && p.hazard_id == null && p.event_id == null) {
      setError("Choose a live or past storm from the scenarios, or switch to What if."); return;
    }
    if (needsPoint(k, p) && !pt) { setError("Pick a point on the map or choose a scenario."); return; }
    setLoading(true); setError(null); setPlaying(false);
    const q = new URLSearchParams(needsPoint(k, p) ? { lat: pt.lat.toFixed(5), lon: pt.lon.toFixed(5) } : {});
    if (k === "earthquake") { q.set("magnitude", p.magnitude); q.set("depth_km", p.depth_km); }
    if (k === "wildfire") {
      q.set("hours", p.hours); q.set("fuel", p.fuel);
      if (p.weather === "custom") ["wind_kmh", "wind_from_deg", "temp_c", "rh"].forEach((f) => q.set(f, p[f]));
    }
    if (k === "flood") { q.set("max_rise_m", p.max_rise_m); q.set("half_km", p.half_km); }
    if (k === "cyclone") {
      if (p.mode === "storm") q.set(p.hazard_id != null ? "hazard_id" : "event_id", p.hazard_id ?? p.event_id);
      else ["heading_deg", "speed_kmh", "wind_kmh", "hours"].forEach((f) => q.set(f, p[f]));
    }
    if (k === "tsunami") ["magnitude", "depth_km", "hours"].forEach((f) => q.set(f, p[f]));
    try {
      const res = await fetch(`${API}/simulate/${k}?${q}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      setResult(data);
      setT(0);
      const width = containerRef.current?.clientWidth || 1200;
      const widthM = data.grid.nx * data.grid.cell_m;
      const big = data.kind === "cyclone" || data.kind === "tsunami";
      let fit = null;
      if (big) {
        // Fit the whole area between the side panels (Mercator makes tall areas taller)
        const height = containerRef.current?.clientHeight || 800;
        const g = data.grid;
        fit = new WebMercatorViewport({ width, height }).fitBounds(
          [[g.west, Math.max(g.south, -80)], [g.east, Math.min(g.north, 80)]],
          { padding: { left: 350, right: 330, top: 130, bottom: 100 } });
      }
      setViewState({
        longitude: fit ? fit.longitude : (data.grid.west + data.grid.east) / 2,
        latitude: fit ? fit.latitude : (data.grid.south + data.grid.north) / 2,
        zoom: fit ? fit.zoom : zoomFor(widthM, pt.lat, width * 0.75),
        pitch: big ? 25 : 52, bearing: big ? 0 : -24, transitionDuration: 2200, transitionInterpolator: new FlyToInterpolator(),
      });
      setTimeout(() => setPlaying(true), 2300);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, [kind, params, point]);

  // Run a request coming from the live map
  useEffect(() => {
    if (!request) return;
    const k = request.kind;
    const p = { ...DEFAULTS[k], ...(request.params || {}) };
    const pt = request.params?.lat != null ? { lat: request.params.lat, lon: request.params.lon } : null;
    setKind(k); setParams(p); setPoint(pt); setResult(null);
    run(k, p, pt);
  }, [request]); // eslint-disable-line react-hooks/exhaustive-deps

  const chooseScenario = (s) => {
    const p = { ...DEFAULTS[s.kind], ...s.params };
    if (s.kind === "wildfire") p.weather = s.params.wind_kmh != null ? "custom" : "forecast";
    if (s.kind === "cyclone") {
      p.mode = s.params.lat != null ? "whatif" : "storm";
      if (p.mode === "storm") p.title = s.title;
    }
    const pt = s.params.lat != null ? { lat: s.params.lat, lon: s.params.lon } : null;
    setKind(s.kind); setParams(p); setPoint(pt); setResult(null);
    run(s.kind, p, pt);
  };

  // Playback
  const end = result?.timeline?.end || 1;
  useEffect(() => {
    if (!playing) return undefined;
    let raf, last = performance.now();
    const tick = (now) => {
      const dt = (now - last) / 1000; last = now;
      setT((v) => {
        const nv = v + (dt * end) / PLAY_SECONDS;
        if (nv >= end) { setPlaying(false); return end; }
        return nv;
      });
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [playing, end]);

  const prep = useMemo(() => (result ? prepare(result) : null), [result]);

  // Precomputed per result
  const extra = useMemo(() => {
    if (!prep || !result) return null;
    const { n, field, nodata, lon, lat } = prep;
    const idx = [];
    for (let k = 0; k < n; k++) {
      if (result.kind === "earthquake" ? field[k] >= 3.5
        : result.kind === "cyclone" ? prep.arrival[k] >= 0 : field[k] !== nodata) idx.push(k);
    }
    let dist = null;
    if (result.kind === "earthquake") {
      dist = new Float32Array(n);
      const { lat: la, lon: lo } = result.params;
      const kx = 111.32 * Math.cos((la * Math.PI) / 180);
      for (let k = 0; k < n; k++) dist[k] = Math.hypot((lon[k] - lo) * kx, (lat[k] - la) * 110.57);
    }
    const flat = result.kind === "cyclone" || result.kind === "tsunami";
    const terrainAt = (plon, plat) => {
      if (flat) return 0;               // basin-scale runs are drawn flat
      const g = result.grid;
      const j = Math.min(prep.nx - 1, Math.max(0, Math.floor(((plon - g.west) / (g.east - g.west)) * prep.nx)));
      const i = Math.min(prep.ny - 1, Math.max(0, Math.floor(((g.north - plat) / (g.north - g.south)) * prep.ny)));
      return Math.max(prep.elev[i * prep.nx + j], 0) * prep.exaggeration;
    };
    return { idx, dist, terrainAt };
  }, [prep, result]);

  // State at time t
  const now = useMemo(() => {
    if (!result || !prep) return null;
    const k = result.kind;
    if (k === "earthquake") {
      const d = result.params.depth_km;
      const rs = Math.sqrt(Math.max(0, (result.timeline.s_kms * t) ** 2 - d * d));
      const rp = Math.sqrt(Math.max(0, (result.timeline.p_kms * t) ** 2 - d * d));
      const reached = result.places.filter((p) => p.s_arrival_s <= t);
      return { rs, rp, reached, people: reached.filter((p) => p.mmi >= 6).reduce((a, p) => a + p.pop, 0) };
    }
    if (k === "cyclone") {
      const eye = stormAt(result.track, t);
      const reached = result.places.filter((p) => p.gale_h != null && p.gale_h <= t);
      return { eye, reached, people: reached.reduce((a, p) => a + p.pop, 0) };
    }
    if (k === "tsunami") {
      const reached = result.places.filter((p) => p.arrival_h != null && p.arrival_h <= t);
      return { reached, people: reached.filter((p) => p.height_m >= 3).reduce((a, p) => a + p.pop, 0) };
    }
    let count = 0;
    for (const kk of extra.idx) if (prep.field[kk] <= t) count++;
    const key = k === "wildfire" ? "arrival_h" : "floods_at_m";
    const reached = result.places.filter((p) => p[key] != null && p[key] <= t);
    return { area: count * prep.cellKm2, reached, people: reached.reduce((a, p) => a + p.pop, 0) };
  }, [result, prep, extra, t]);

  // ── deck.gl layers ──
  const layers = useMemo(() => {
    const out = [basemap(tiles === "satellite" ? SAT_TILES : DARK_TILES)];
    if (point && !result) {
      out.push(new ScatterplotLayer({
        id: "pick", data: [point], getPosition: (d) => [d.lon, d.lat], radiusUnits: "pixels",
        getRadius: 9, stroked: true, filled: true, getFillColor: [227, 195, 157, 90], getLineColor: [227, 195, 157, 255],
        lineWidthUnits: "pixels", getLineWidth: 2,
      }));
    }
    if (!prep || !result) return out;
    const { positions, terrainColors, g, field, elev, exaggeration } = prep;
    const cell = g.cell_m;
    // Basin-scale runs are drawn as images (continuous at any latitude), local ones as 3D dots
    const big = result.kind === "cyclone" || result.kind === "tsunami";
    const z = (k) => positions[k * 3 + 2];
    if (big) {
      out.push(gridImage("terrain-img", g, paint(prep.nx, prep.ny, (d) => d.set(terrainColors))));
    } else out.push(new ScatterplotLayer({
      id: "terrain", data: { length: prep.n },
      getPosition: (_, { index }) => [positions[index * 3], positions[index * 3 + 1], positions[index * 3 + 2]],
      getFillColor: (_, { index }) => terrainColors.subarray(index * 4, index * 4 + 4),
      radiusUnits: "meters", getRadius: cell * 0.36, billboard: false, stroked: false,
    }));

    const kind_ = result.kind;
    const lift = Math.max(cell * 0.05, 8);
    if (kind_ === "wildfire") {
      out.push(new ScatterplotLayer({
        id: "fire", data: extra.idx,
        getPosition: (k) => [prep.lon[k], prep.lat[k], z(k) + lift],
        getFillColor: (k) => {
          if (field[k] > t) return [0, 0, 0, 0];
          const c = fireColor(Math.min(1, (t - field[k]) / 8));
          return [c[0], c[1], c[2], 245];
        },
        getRadius: (k) => (field[k] <= t && t - field[k] < 0.6 ? cell * 0.62 : cell * 0.46),
        radiusUnits: "meters", billboard: false,
        updateTriggers: { getFillColor: t, getRadius: t },
      }));
    } else if (kind_ === "flood") {
      const base = result.summary.base_elevation_m;
      const maxRise = result.timeline.end;
      out.push(new ScatterplotLayer({
        id: "water", data: extra.idx,
        getPosition: (k) => [prep.lon[k], prep.lat[k], Math.max((base + t) * exaggeration, z(k)) + lift],
        getFillColor: (k) => {
          if (field[k] > t) return [0, 0, 0, 0];
          const c = waterColor(Math.min(1, (base + t - elev[k]) / Math.max(maxRise * 0.7, 0.5)));
          return [c[0], c[1], c[2], 225];
        },
        getRadius: cell * 0.5, radiusUnits: "meters", billboard: false,
        updateTriggers: { getFillColor: t, getPosition: t },
      }));
    } else if (kind_ === "cyclone") {
      const { arrival } = prep;
      out.push(gridImage("swath-img", g, paint(prep.nx, prep.ny, (d) => {
        for (const k of extra.idx) {
          if (arrival[k] > t) continue;
          const c = windColor(field[k]);
          d[k * 4] = c[0]; d[k * 4 + 1] = c[1]; d[k * 4 + 2] = c[2]; d[k * 4 + 3] = 165;
        }
      })));
      const tr = result.track;
      const segs = [];
      for (let i = 1; i < tr.length; i++) segs.push({ path: [[tr[i - 1].lon, tr[i - 1].lat], [tr[i].lon, tr[i].lat]], fc: tr[i].forecast, w: tr[i].wind_kmh });
      out.push(new PathLayer({
        id: "track", data: segs, getPath: (d) => d.path, widthUnits: "pixels",
        getWidth: (d) => (d.fc ? 2 : 3), getColor: (d) => (d.fc ? [255, 255, 255, 150] : [...windColor(d.w), 255]),
      }));
      const eye = now.eye;
      if (eye) {
        out.push(new ScatterplotLayer({
          id: "wind-radii", data: [{ r: eye.r_gale_km, c: [255, 255, 255, 200] }, { r: eye.r_hur_km, c: [255, 143, 32, 255] }].filter((d) => d.r > 0),
          getPosition: [eye.lon, eye.lat, lift * 6], getRadius: (d) => d.r * 1000,
          radiusUnits: "meters", filled: false, stroked: true, getLineColor: (d) => d.c,
          lineWidthUnits: "pixels", getLineWidth: 2, updateTriggers: { getRadius: t },
        }));
        out.push(new ScatterplotLayer({
          id: "eye", data: [eye], getPosition: (d) => [d.lon, d.lat, lift * 7],
          getRadius: 8, radiusUnits: "pixels", getFillColor: (d) => [...windColor(d.wind_kmh), 255], stroked: true,
          getLineColor: [6, 8, 10, 255], lineWidthUnits: "pixels", getLineWidth: 2, updateTriggers: { getPosition: t },
        }));
      }
    } else if (kind_ === "tsunami") {
      const span = Math.max(result.timeline.end * 0.5, 1);
      out.push(gridImage("wave-img", g, paint(prep.nx, prep.ny, (d) => {
        for (const k of extra.idx) {
          if (field[k] > t) continue;
          const age = Math.min(1, (t - field[k]) / span);
          const c = waveColor(age);
          d[k * 4] = c[0]; d[k * 4 + 1] = c[1]; d[k * 4 + 2] = c[2]; d[k * 4 + 3] = 235 - 120 * age;
        }
      })));
    } else {
      const top = prep.elevHi * exaggeration + lift * 8;
      out.push(new ScatterplotLayer({
        id: "shaking", data: extra.idx,
        getPosition: (k) => [prep.lon[k], prep.lat[k], z(k) + lift],
        getFillColor: (k) => {
          if (extra.dist[k] > now.rs) return [0, 0, 0, 0];
          const c = mmiColor(field[k]);
          return [c[0], c[1], c[2], 200];
        },
        getRadius: cell * 0.46, radiusUnits: "meters", billboard: false,
        updateTriggers: { getFillColor: now.rs },
      }));
      out.push(new ScatterplotLayer({
        id: "waves", data: [{ r: now.rp, c: [166, 236, 255, 230] }, { r: now.rs, c: [255, 255, 255, 255] }],
        getPosition: [result.params.lon, result.params.lat, top], getRadius: (d) => d.r * 1000,
        radiusUnits: "meters", filled: false, stroked: true, getLineColor: (d) => d.c,
        lineWidthUnits: "pixels", getLineWidth: 2, updateTriggers: { getRadius: t },
      }));
    }

    // Origin
    if (kind_ !== "cyclone") out.push(new ScatterplotLayer({
      id: "origin", data: [result.params], getPosition: (d) => [d.lon, d.lat, extra.terrainAt(d.lon, d.lat) + lift * 3],
      getRadius: 7, radiusUnits: "pixels", getFillColor: [255, 255, 255, 255], stroked: true,
      getLineColor: [6, 8, 10, 255], lineWidthUnits: "pixels", getLineWidth: 2,
    }));

    // Places: highlighted once the hazard reaches them
    const reached = new Set(now.reached.map((p) => p.name + p.lon));
    const hazardRgb = kind_ === "wildfire" ? [255, 138, 61] : kind_ === "flood" ? [76, 184, 255] : null;
    const rgbOf = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
    const placeRgb = (p) => (!reached.has(p.name + p.lon) ? [235, 240, 238]
      : kind_ === "cyclone" ? windColor(p.peak_kmh)
        : kind_ === "tsunami" ? rgbOf(THREATS[p.threat].color)
          : (hazardRgb || mmiColor(p.mmi).map(Math.round)));
    out.push(new ScatterplotLayer({
      id: "places", data: result.places,
      getPosition: (p) => [p.lon, p.lat, extra.terrainAt(p.lon, p.lat) + lift * 4],
      getRadius: (p) => Math.max(3, Math.min(9, Math.sqrt(p.pop) / 120)), radiusUnits: "pixels",
      getFillColor: (p) => [...placeRgb(p), 255], stroked: true, getLineColor: [6, 8, 10, 230],
      lineWidthUnits: "pixels", getLineWidth: 1.5, pickable: true,
      updateTriggers: { getFillColor: now.reached.length },
    }));
    const labelled = result.places.slice().sort((a, b) => b.pop - a.pop).slice(0, 14);
    out.push(new TextLayer({
      id: "place-labels", data: labelled,
      getPosition: (p) => [p.lon, p.lat, extra.terrainAt(p.lon, p.lat) + lift * 4],
      getText: (p) => p.name, getSize: 12, getColor: (p) => [...placeRgb(p), 255],
      getPixelOffset: [0, -16], fontFamily: "Inter Variable, Segoe UI, sans-serif", fontWeight: 600,
      characterSet: "auto", fontSettings: { sdf: true }, outlineWidth: 3, outlineColor: [6, 8, 10, 255],
      billboard: true, updateTriggers: { getColor: now.reached.length },
    }));
    return out;
  }, [prep, result, extra, now, t, tiles, point]);

  const onMapClick = useCallback((info) => {
    if (!picking || !info.coordinate) return;
    setPoint({ lon: info.coordinate[0], lat: info.coordinate[1] });
    setResult(null);
    setPicking(false);
  }, [picking]);

  // ── Derived display values ──
  const stats = useMemo(() => {
    if (!result || !now) return null;
    if (result.kind === "earthquake") {
      return [
        { value: t.toFixed(0), unit: "S", label: "Since origin" },
        { value: MMI_LABELS[Math.round(result.summary.max_mmi)], unit: "", label: `Peak intensity · ${MMI_WORDS[Math.round(result.summary.max_mmi)]}` },
        { value: fmtPop(now.people), unit: "", label: "People in places shaken VI+" },
      ];
    }
    if (result.kind === "cyclone") {
      const w = now.eye?.wind_kmh ?? 0;
      return [
        { value: fmtUtc(result.timeline.start, t), unit: "UTC", label: now.eye?.forecast ? "Forecast position" : "Observed position" },
        { value: Math.round(w), unit: "KM/H", label: windClass(w)[3] },
        { value: fmtPop(now.people), unit: "", label: `People in ${now.reached.length} places with gale winds` },
      ];
    }
    if (result.kind === "tsunami") {
      return [
        { value: hhmm(t), unit: "", label: "After the earthquake" },
        { value: String(now.reached.length), unit: "", label: "Coastal places reached" },
        { value: fmtPop(now.people), unit: "", label: "People in places with waves over 3 m" },
      ];
    }
    if (result.kind === "wildfire") {
      const [h, m] = fmtDuration(t);
      return [
        { value: now.area < 10 ? now.area.toFixed(1) : Math.round(now.area).toLocaleString(), unit: "KM²", label: "Burned area" },
        { value: `${h}`, unit: `HR ${String(m).padStart(2, "0")} MIN`, label: "After ignition" },
        { value: fmtPop(now.people), unit: "", label: `People in ${now.reached.length} places reached` },
      ];
    }
    return [
      { value: t.toFixed(1), unit: "M", label: result.summary.mode === "coastal surge" ? "Surge above sea level" : "Water rise" },
      { value: now.area < 10 ? now.area.toFixed(1) : Math.round(now.area).toLocaleString(), unit: "KM²", label: "Flooded ground" },
      { value: fmtPop(now.people), unit: "", label: `People in ${now.reached.length} places flooded` },
    ];
  }, [result, now, t]);

  const placeStatus = (p) => {
    if (result.kind === "earthquake") {
      return { reached: p.s_arrival_s <= t, main: MMI_LABELS[Math.round(p.mmi)], color: mmiCss(p.mmi),
               sub: `S-wave ${p.s_arrival_s.toFixed(0)} s · warning ${p.warning_s.toFixed(0)} s` };
    }
    if (result.kind === "cyclone") {
      const c = windClass(p.peak_kmh);
      return { reached: p.gale_h != null && p.gale_h <= t, main: `${p.peak_kmh}`, color: c[1],
               sub: `${c[3]} · gales from ${fmtUtc(result.timeline.start, p.gale_h ?? 0)} UTC` };
    }
    if (result.kind === "tsunami") {
      const a = p.arrival_h;
      return { reached: a != null && a <= t, main: `${p.far ? "≈" : ""}${p.height_m < 10 ? p.height_m.toFixed(1) : Math.round(p.height_m)} m`,
               color: THREATS[p.threat].color,
               sub: a == null ? `not reached in ${result.timeline.end} h · ${p.dist_km} km` : `arrives ${hhmm(a)} · ${p.dist_km} km` };
    }
    if (result.kind === "wildfire") {
      const a = p.arrival_h;
      return { reached: a != null && a <= t, main: a == null ? "—" : `${fmtDuration(a)[0]}h${String(fmtDuration(a)[1]).padStart(2, "0")}`,
               color: "var(--fire)", sub: a == null ? `not reached · ${p.dist_km} km` : `fire arrives · ${p.dist_km} km` };
    }
    const f = p.floods_at_m;
    return { reached: f != null && f <= t, main: f == null ? "—" : `+${f.toFixed(1)} m`, color: "var(--water)",
             sub: f == null ? `stays dry · ${p.dist_km} km` : `floods when water rises ${f.toFixed(1)} m` };
  };

  const timeLabel = !result ? "" : result.kind === "earthquake" ? `${t.toFixed(0)} s / ${end} s`
    : result.kind === "cyclone" ? `${Math.round(t)} h / ${Math.round(end)} h`
    : result.kind === "tsunami" ? `${hhmm(t)} / ${end} h`
    : result.kind === "wildfire" ? `${t.toFixed(1)} h / ${end} h` : `+${t.toFixed(1)} m / ${end} m`;

  const p = params;
  const set = (patch) => setParams((v) => ({ ...v, ...patch }));
  const groups = ["Live", "Historical", "What if"];

  return (
    <div ref={containerRef} style={{ position: "absolute", inset: 0, background: "#0f2747" }}>
      {mode === "3d" || !prep ? (
        <DeckGL viewState={viewState} onViewStateChange={({ viewState: v }) => setViewState(v)}
                controller={{ dragRotate: true, touchRotate: true }} layers={layers} onClick={onMapClick}
                getCursor={({ isDragging }) => (picking ? "crosshair" : isDragging ? "grabbing" : "grab")}
                getTooltip={({ object, layer }) => layer?.id === "places" && object
                  ? { html: `<b>${object.name}</b><br/>${object.country || ""} · ${fmtPop(object.pop)} people`, className: "deck-tooltip" }
                  : null} />
      ) : (
        <LayerStack prep={prep} result={result} t={t} />
      )}

      {/* Vignette so panels read over the map */}
      <div style={{ position: "absolute", inset: 0, pointerEvents: "none",
                    background: "radial-gradient(ellipse at center, transparent 55%, rgba(5,6,7,0.65) 100%)" }} />

      {/* ── Left: scenario and parameters ── */}
      <aside className="glass" style={{ position: "absolute", top: 16, left: 16, bottom: 16, width: 316,
                                        display: "flex", flexDirection: "column", overflow: "hidden", zIndex: 5 }}>
        <div style={{ padding: "18px 18px 12px" }}>
          <div className="eyebrow" style={{ color: "var(--accent)" }}>Simulation studio</div>
          <div className="big-number" style={{ fontSize: 26, marginTop: 6 }}>What happens next?</div>
          <div style={{ color: "var(--text-2)", marginTop: 6, lineHeight: 1.5 }}>
            Real terrain and weather, published models. Pick a scenario or any point on Earth.
          </div>
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, padding: "0 18px 12px" }}>
          {Object.entries(KINDS).map(([k, m]) => (
            <button key={k} className={`pill ${kind === k ? "active" : ""}`} style={{ flex: "1 0 28%", justifyContent: "center", padding: 0 }}
                    onClick={() => { setKind(k); setParams({ ...DEFAULTS[k] }); setResult(null); }}>
              <Icon name={m.icon} size={14} /> {m.label}
            </button>
          ))}
        </div>
        <div style={{ flex: 1, overflowY: "auto", padding: "0 18px 12px" }}>
          <div className="eyebrow" style={{ margin: "6px 0 8px" }}>Scenarios</div>
          {groups.map((grp) => {
            const list = scenarios.filter((s) => s.kind === kind && s.group === grp);
            if (!list.length) return null;
            return (
              <div key={grp} style={{ marginBottom: 8 }}>
                <div style={{ fontSize: 11, color: "var(--text-3)", margin: "2px 0 4px" }}>{grp}</div>
                {list.map((s) => (
                  <button key={s.title} className="chip-toggle" onClick={() => chooseScenario(s)}>
                    {grp === "Live" ? <span className="live-dot" /> : <Icon name="target" size={14} style={{ color: "var(--text-3)" }} />}
                    <span style={{ lineHeight: 1.35 }}>{s.title}</span>
                  </button>
                ))}
              </div>
            );
          })}

          {kind === "cyclone" && (<>
            <div className="eyebrow" style={{ margin: "14px 0 8px" }}>Storm</div>
            <Segmented small value={p.mode} onChange={(v) => set({ mode: v })} options={[["storm", "Real storm"], ["whatif", "What if"]]} />
            <div style={{ fontSize: 11.5, color: "var(--text-3)", lineHeight: 1.5, margin: "8px 0 4px" }}>
              {p.mode === "storm"
                ? (p.title ? <>Selected: <span style={{ color: "var(--text)" }}>{p.title}</span></> : "Choose a live or past storm above. Its track and forecast come from GDACS.")
                : "A straight track through the point you pick (its landfall), with the heading, speed and wind below."}
            </div>
          </>)}
          {needsPoint(kind, p) && (<>
          <div className="eyebrow" style={{ margin: "14px 0 8px" }}>{kind === "cyclone" ? "Landfall point" : kind === "tsunami" ? "Epicentre (at sea)" : "Location"}</div>
          <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 14 }}>
            <div style={{ flex: 1, fontVariantNumeric: "tabular-nums", color: point ? "var(--text)" : "var(--text-3)", fontSize: 12.5 }}>
              {point ? `${point.lat.toFixed(3)}°, ${point.lon.toFixed(3)}°` : "No point yet"}
            </div>
            <button className={`pill ${picking ? "accent" : ""}`} onClick={() => setPicking((v) => !v)}>
              <Icon name="target" size={14} /> {picking ? "Click the map…" : "Pick on map"}
            </button>
          </div>
          </>)}

          <div className="eyebrow" style={{ margin: "6px 0 10px" }}>Parameters</div>
          {kind === "earthquake" && (<>
            <Slider label="Magnitude" value={p.magnitude} min={4.5} max={9.5} step={0.1} onChange={(v) => set({ magnitude: v })} fmt={(v) => `M${v.toFixed(1)}`} />
            <Slider label="Depth" value={p.depth_km} min={0} max={300} step={5} onChange={(v) => set({ depth_km: v })} fmt={(v) => `${v} km`} />
          </>)}
          {kind === "wildfire" && (<>
            <div style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 6 }}>Fuel</div>
            <Segmented small value={p.fuel} onChange={(v) => set({ fuel: v })} options={[["grass", "Grassland"], ["forest", "Forest"]]} />
            <div style={{ height: 12 }} />
            <Slider label="Duration" value={p.hours} min={3} max={48} step={1} onChange={(v) => set({ hours: v })} fmt={(v) => `${v} h`} />
            <div style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 6 }}>Weather</div>
            <Segmented small value={p.weather} onChange={(v) => set({ weather: v })}
                       options={[["forecast", "Live forecast"], ["custom", "Set it"]]} />
            <div style={{ height: 12 }} />
            {p.weather === "custom" && (<>
              <Slider label="Wind" value={p.wind_kmh} min={0} max={100} step={1} onChange={(v) => set({ wind_kmh: v })} fmt={(v) => `${v} km/h`} />
              <Slider label="Wind from" value={p.wind_from_deg} min={0} max={359} step={1} onChange={(v) => set({ wind_from_deg: v })}
                      fmt={(v) => `${v}° ${["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(v / 45) % 8]}`} />
              <Slider label="Temperature" value={p.temp_c} min={0} max={48} step={1} onChange={(v) => set({ temp_c: v })} fmt={(v) => `${v} °C`} />
              <Slider label="Humidity" value={p.rh} min={3} max={90} step={1} onChange={(v) => set({ rh: v })} fmt={(v) => `${v}%`} />
            </>)}
          </>)}
          {kind === "cyclone" && p.mode === "whatif" && (<>
            <Slider label="Peak wind" value={p.wind_kmh} min={70} max={300} step={5} onChange={(v) => set({ wind_kmh: v })}
                    fmt={(v) => `${v} km/h · ${windClass(v)[3]}`} />
            <Slider label="Heading" value={p.heading_deg} min={0} max={359} step={5} onChange={(v) => set({ heading_deg: v })}
                    fmt={(v) => `${v}° ${["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(v / 45) % 8]}`} />
            <Slider label="Forward speed" value={p.speed_kmh} min={5} max={40} step={1} onChange={(v) => set({ speed_kmh: v })} fmt={(v) => `${v} km/h`} />
            <Slider label="Duration" value={p.hours} min={24} max={96} step={6} onChange={(v) => set({ hours: v })} fmt={(v) => `${v} h`} />
          </>)}
          {kind === "cyclone" && p.mode === "storm" && (
            <div style={{ fontSize: 11.5, color: "var(--text-3)", lineHeight: 1.5 }}>A real storm uses its own advisories: no settings.</div>
          )}
          {kind === "tsunami" && (<>
            <Slider label="Magnitude" value={p.magnitude} min={6.5} max={9.5} step={0.1} onChange={(v) => set({ magnitude: v })} fmt={(v) => `M${v.toFixed(1)}`} />
            <Slider label="Depth" value={p.depth_km} min={0} max={100} step={5} onChange={(v) => set({ depth_km: v })} fmt={(v) => `${v} km`} />
            <Slider label="Time to follow" value={p.hours} min={1} max={24} step={1} onChange={(v) => set({ hours: v })} fmt={(v) => `${v} h`} />
            <div style={{ fontSize: 11.5, color: "var(--text-3)", lineHeight: 1.5 }}>
              Pick a point at sea on a subduction zone (where most big tsunamis start). Longer times cover a wider ocean.
            </div>
          </>)}
          {kind === "flood" && (<>
            <Slider label="Water rise" value={p.max_rise_m} min={1} max={20} step={0.5} onChange={(v) => set({ max_rise_m: v })} fmt={(v) => `${v} m`} />
            <Slider label="Area" value={p.half_km} min={5} max={50} step={1} onChange={(v) => set({ half_km: v })} fmt={(v) => `${v * 2} km wide`} />
            <div style={{ fontSize: 11.5, color: "var(--text-3)", lineHeight: 1.5 }}>
              Pick a point in a river for river flooding, or in the sea for a storm surge.
            </div>
          </>)}
        </div>
        <div style={{ padding: 14, borderTop: "1px solid var(--line)" }}>
          {error && <div style={{ color: "#ff8f8f", fontSize: 12, marginBottom: 8, lineHeight: 1.45 }}>{error}</div>}
          <button className="pill accent" style={{ width: "100%", height: 38, justifyContent: "center", fontSize: 13 }}
                  disabled={loading} onClick={() => run()}>
            {loading ? <><span className="spinner" /> Running on real terrain…</> : <><Icon name="play" size={14} fill /> Run simulation</>}
          </button>
        </div>
      </aside>

      {/* ── Top: big numbers ── */}
      {stats && (
        <div className="glass fade-up" style={{ position: "absolute", top: 16, left: 348, maxWidth: "calc(100% - 348px - 330px)",
                                                padding: "14px 22px 16px", display: "flex", gap: 36,
                                                pointerEvents: "none", zIndex: 4, flexWrap: "wrap" }}>
          {stats.map((s) => <BigStat key={s.label} {...s} />)}
        </div>
      )}

      {!result && !loading && (
        <div style={{ position: "absolute", left: "50%", top: "50%", transform: "translate(-20%, -50%)", textAlign: "center",
                      pointerEvents: "none", color: "var(--text-2)", zIndex: 3 }}>
          <Icon name="cube" size={34} style={{ color: "var(--accent)", opacity: 0.8 }} />
          <div className="big-number" style={{ fontSize: 20, color: "var(--text)", margin: "10px 0 6px" }}>
            {picking ? "Click anywhere on the map" : "Choose a scenario to begin"}
          </div>
          <div>{KINDS[kind].hint}</div>
        </div>
      )}

      {/* ── Right: view controls, places, model ── */}
      {result && (
        <aside className="glass fade-up" style={{ position: "absolute", top: 16, right: 16, bottom: 104, width: 300,
                                                  display: "flex", flexDirection: "column", overflow: "hidden", zIndex: 5 }}>
          <div style={{ display: "flex", gap: 6, padding: 12, borderBottom: "1px solid var(--line)" }}>
            <Segmented small value={mode} onChange={setMode} options={[["3d", "3D terrain"], ["stack", "Layer stack"]]} />
            {mode === "3d" && (
              <button className="pill icon" style={{ marginLeft: "auto", width: 26, height: 26 }}
                      title={tiles === "dark" ? "Satellite base" : "Dark base"}
                      onClick={() => setTiles((v) => (v === "dark" ? "satellite" : "dark"))}>
                <Icon name={tiles === "dark" ? "satellite" : "globe"} size={14} />
              </button>
            )}
          </div>
          <div style={{ padding: "12px 14px", borderBottom: "1px solid var(--line)", display: "grid", gap: 12 }}>
            {result.kind === "earthquake" && (
              <div>
                <div className="eyebrow" style={{ marginBottom: 6 }}>Intensity (MMI)</div>
                <div style={{ display: "flex", gap: 2 }}>
                  {[4, 5, 6, 7, 8, 9, 10].map((m) => (
                    <div key={m} style={{ flex: 1, textAlign: "center" }}>
                      <div style={{ height: 6, borderRadius: 2, background: mmiCss(m) }} />
                      <div style={{ fontSize: 10.5, color: "var(--text-3)", marginTop: 3 }}>{MMI_LABELS[m]}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {result.kind === "wildfire" && <Gradient title="Time since fire arrived" stops={FIRE_CSS} left="front" right="8 h+" />}
            {result.kind === "flood" && <Gradient title="Water depth" stops={WATER_CSS} left="shallow" right="deep" />}
            {result.kind === "cyclone" && (
              <div>
                <div className="eyebrow" style={{ marginBottom: 6 }}>Peak wind (Saffir-Simpson)</div>
                <div style={{ display: "flex", gap: 2 }}>
                  {WIND_CLASSES.slice(1).map(([kmh, c, short, words]) => (
                    <div key={short} style={{ flex: 1, textAlign: "center" }} title={`${words}: ${kmh}+ km/h`}>
                      <div style={{ height: 6, borderRadius: 2, background: c }} />
                      <div style={{ fontSize: 10.5, color: "var(--text-3)", marginTop: 3 }}>{short}</div>
                    </div>
                  ))}
                </div>
                <div style={{ fontSize: 11, color: "var(--text-3)", marginTop: 6 }}>
                  Rings: gale-force (white) and hurricane-force (orange) winds now. Thin white track: forecast.
                </div>
              </div>
            )}
            {result.kind === "tsunami" && (<>
              <Gradient title="Wave · time since it passed" stops={WAVE_CSS} left="front" right={`${result.timeline.end / 2} h+`} />
              <div>
                <div className="eyebrow" style={{ marginBottom: 6 }}>Expected height on the coast</div>
                <div style={{ display: "flex", gap: 2 }}>
                  {["minor", "currents", "tsunami", "major"].map((k) => (
                    <div key={k} style={{ flex: 1, textAlign: "center" }}>
                      <div style={{ height: 6, borderRadius: 2, background: THREATS[k].color }} />
                      <div style={{ fontSize: 10.5, color: "var(--text-3)", marginTop: 3 }}>{THREATS[k].label}</div>
                    </div>
                  ))}
                </div>
              </div>
            </>)}
            <Gradient title={`Terrain · ${prep.exaggeration.toFixed(1)}× vertical`} stops={TERRAIN_CSS}
                      left={`${Math.round(Math.max(prep.elevLo, 0))} m`} right={`${Math.round(prep.elevHi)} m`} />
          </div>
          {result.kind === "cyclone" && result.summary.landfalls?.length > 0 && (
            <div style={{ padding: "10px 14px", borderBottom: "1px solid var(--line)" }}>
              <div className="eyebrow" style={{ marginBottom: 6 }}>Landfalls</div>
              {result.summary.landfalls.map((l) => (
                <div key={l.t_h} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12, marginBottom: 4 }}>
                  <span className="dot" style={{ background: windClass(l.wind_kmh)[1] }} />
                  <span style={{ flex: 1 }}>{fmtUtc(result.timeline.start, l.t_h)} UTC · {l.category}</span>
                  <button className="pill" style={{ height: 24, fontSize: 11 }} title="Storm surge at this landfall (flood simulation)"
                          onClick={() => chooseScenario({ kind: "flood", params: { lat: l.lat, lon: l.lon, max_rise_m: 5, half_km: 30 } })}>
                    Surge
                  </button>
                </div>
              ))}
            </div>
          )}
          {result.kind === "tsunami" && (result.summary.deep || result.summary.reached_domain_edge) && (
            <div style={{ padding: "10px 14px", borderBottom: "1px solid var(--line)", fontSize: 11.5, color: "var(--text-2)", lineHeight: 1.5 }}>
              {result.summary.deep && <div>Deep earthquakes (over 100 km) rarely cause tsunamis: these heights are a worst case.</div>}
              {result.summary.reached_domain_edge && <div>The wave leaves the area within {result.timeline.end} h; follow it longer to see farther coasts.</div>}
            </div>
          )}
          <div style={{ padding: "12px 14px 4px" }} className="eyebrow">
            {result.kind === "cyclone" ? "Places with gale winds" : result.kind === "tsunami" ? "Coastal places" : "Places in the area"} · {result.places.length}
          </div>
          <div style={{ flex: 1, overflowY: "auto", padding: "0 8px 8px" }}>
            {result.places.length === 0 && <div style={{ color: "var(--text-3)", padding: 8 }}>
              {result.kind === "cyclone" ? "No towns over 10,000 people get gale-force winds." : result.kind === "tsunami" ? "No coastal towns over 5,000 people in the area." : "No towns over 500 people here."}
            </div>}
            {result.places.map((pl) => {
              const st = placeStatus(pl);
              return (
                <div key={pl.name + pl.lon} style={{ display: "flex", gap: 10, alignItems: "center", padding: "8px 6px",
                                                    borderBottom: "1px solid var(--line)", opacity: st.reached ? 1 : 0.55,
                                                    transition: "opacity .3s" }}>
                  <span className="dot" style={{ background: st.reached ? st.color : "transparent", border: `1.5px solid ${st.color}` }} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontWeight: 600, fontSize: 12.5, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{pl.name}</div>
                    <div style={{ fontSize: 11, color: "var(--text-3)" }}>{fmtPop(pl.pop)} · {st.sub}</div>
                  </div>
                  <div className="big-number" style={{ fontSize: 15 }}>{st.main}</div>
                </div>
              );
            })}
          </div>
          <details style={{ borderTop: "1px solid var(--line)", padding: "10px 14px" }}>
            <summary style={{ cursor: "pointer", fontSize: 12, color: "var(--text-2)" }}>Model and limits</summary>
            <ul style={{ margin: "8px 0 0", paddingLeft: 16, color: "var(--text-3)", fontSize: 11.5, lineHeight: 1.55 }}>
              {result.assumptions.map((a) => <li key={a}>{a}</li>)}
            </ul>
          </details>
        </aside>
      )}

      {/* ── Bottom: timeline ── */}
      {result && (
        <div className="glass fade-up" style={{ position: "absolute", left: 348, right: 332, bottom: 16, padding: "12px 16px",
                                                 display: "flex", alignItems: "center", gap: 14, zIndex: 5 }}>
          <button className="pill accent icon" style={{ width: 38, height: 38 }} aria-label={playing ? "Pause" : "Play"}
                  onClick={() => { if (t >= end) setT(0); setPlaying((v) => !v); }}>
            <Icon name={playing ? "pause" : "play"} size={15} fill />
          </button>
          <button className="pill icon" aria-label="Restart" onClick={() => { setT(0); setPlaying(true); }}>
            <Icon name="replay" size={14} />
          </button>
          <div style={{ flex: 1 }}>
            <input type="range" className="range" min={0} max={end} step={end / 500} value={t}
                   style={{ "--fill": `${(t / end) * 100}%` }}
                   onChange={(e) => { setPlaying(false); setT(Number(e.target.value)); }} aria-label="Simulation time" />
            {result.kind === "wildfire" && result.weather && (
              <div style={{ display: "flex", justifyContent: "space-between", marginTop: 2 }} aria-hidden="true">
                {result.weather.filter((_, i) => i % Math.max(1, Math.round(result.weather.length / 12)) === 0).map((w) => (
                  <span key={w.time} title={`${w.wind_kmh} km/h from ${w.wind_from_deg}°`}
                        style={{ display: "flex", alignItems: "center", gap: 3, fontSize: 10, color: "var(--text-3)" }}>
                    <span style={{ display: "inline-block", transform: `rotate(${w.wind_from_deg + 180}deg)`, color: "var(--text-2)" }}>↑</span>
                    {Math.round(w.wind_kmh)}
                  </span>
                ))}
              </div>
            )}
          </div>
          <div className="big-number" style={{ fontSize: 15, minWidth: 110, textAlign: "right" }}>{timeLabel}</div>
        </div>
      )}
    </div>
  );
}

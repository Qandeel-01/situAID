import React, { useEffect, useMemo, useRef, useState } from "react";
import { contours } from "d3-contour";
import { fireColor, mmiColor, waterColor, waveColor, windColor } from "./simData.js";

const S = 440;              // plane size in CSS px
const GAP = 92;             // distance between planes when exploded

/** Paint one plane: fn(ctx, scale) draws in grid coordinates scaled to S. */
function Plane({ index, label, draw, deps, solid, explode }) {
  const ref = useRef(null);
  useEffect(() => {
    const c = ref.current;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    c.width = S * dpr; c.height = S * dpr;
    const ctx = c.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, S, S);
    draw(ctx);
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div style={{
      position: "absolute", left: 0, top: 0, width: S, height: S,
      transform: `translateZ(${explode ? index * GAP : index * 2}px)`,
      transition: "transform 1.1s cubic-bezier(.2,.8,.2,1)",
      border: "1px solid rgba(255,255,255,0.38)",
      background: solid ? "#0c2242" : "rgba(5,6,7,0.08)",
      transformStyle: "preserve-3d",
    }}>
      <canvas ref={ref} style={{ width: S, height: S, display: "block" }} />
      <div style={{
        position: "absolute", left: -14, top: S - 16, transform: "translateX(-100%)",
        whiteSpace: "nowrap",
        fontFamily: "var(--display)", fontWeight: 700, fontSize: 12, letterSpacing: "0.14em",
        color: "#f4f6f5", textTransform: "uppercase",
      }}>
        {label}
      </div>
    </div>
  );
}

export default function LayerStack({ prep, result, t }) {
  const [explode, setExplode] = useState(false);
  useEffect(() => { const id = setTimeout(() => setExplode(true), 60); return () => clearTimeout(id); }, []);
  const { nx, ny, elev, field, nodata } = prep;
  const sx = S / nx, sy = S / ny;
  const kind = result.kind;

  const lines = useMemo(() => {
    const vals = Array.from(elev, (v) => Math.max(v, 0));
    const hi = prep.elevHi, lo = Math.max(0, prep.elevLo);
    const step = (hi - lo) / 14 || 1;
    const th = Array.from({ length: 14 }, (_, i) => lo + step * (i + 0.5));
    return contours().size([nx, ny]).thresholds(th)(vals);
  }, [prep]); // eslint-disable-line react-hooks/exhaustive-deps

  const places = useMemo(() => result.places.slice(0, 40).map((p) => ({
    ...p,
    x: ((p.lon - result.grid.west) / (result.grid.east - result.grid.west)) * S,
    y: ((result.grid.north - p.lat) / (result.grid.north - result.grid.south)) * S,
  })).filter((p) => p.x >= 0 && p.x <= S && p.y >= 0 && p.y <= S), [result]);
  const tagged = places.slice().sort((a, b) => b.pop - a.pop).slice(0, 5);

  const drawRelief = (ctx) => {
    const img = ctx.createImageData(nx, ny);
    const c = prep.terrainColors;
    for (let k = 0; k < nx * ny; k++) {
      const land = elev[k] > 0;
      const gray = land ? (0.3 * c[k * 4] + 0.59 * c[k * 4 + 1] + 0.11 * c[k * 4 + 2]) * 1.15 : 8;
      img.data.set([gray, gray, gray, 255], k * 4);
    }
    const tmp = document.createElement("canvas");
    tmp.width = nx; tmp.height = ny;
    tmp.getContext("2d").putImageData(img, 0, 0);
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(tmp, 0, 0, S, S);
  };

  const drawContours = (ctx) => {
    ctx.lineWidth = 0.7;
    lines.forEach((mp, i) => {
      ctx.strokeStyle = `rgba(235,240,238,${0.25 + 0.5 * (i / lines.length)})`;
      ctx.beginPath();
      for (const poly of mp.coordinates) for (const ring of poly) {
        ring.forEach(([x, y], q) => (q ? ctx.lineTo(x * sx, y * sy) : ctx.moveTo(x * sx, y * sy)));
      }
      ctx.stroke();
    });
  };

  const drawPeople = (ctx) => {
    for (const p of places) {
      const r = Math.max(1.5, Math.sqrt(p.pop) / 90);
      ctx.beginPath();
      ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(255,255,255,0.85)";
      ctx.fill();
    }
    ctx.font = "600 10px Inter Variable, sans-serif";
    ctx.fillStyle = "#fff";
    for (const p of tagged) ctx.fillText(p.name.toUpperCase(), p.x + 6, p.y - 5);
  };

  const drawHazard = (ctx) => {
    const img = ctx.createImageData(nx, ny);
    const d = img.data;
    if (kind === "earthquake") {
      const s = result.timeline.s_kms, depth = result.params.depth_km;
      const rs = Math.sqrt(Math.max(0, (s * t) ** 2 - depth ** 2));
      const cx = nx / 2, cy = ny / 2, cellKm = result.grid.cell_m / 1000;
      for (let i = 0; i < ny; i++) for (let j = 0; j < nx; j++) {
        const k = i * nx + j;
        if (Math.hypot(j + 0.5 - cx, i + 0.5 - cy) * cellKm > rs || field[k] < 4) continue;
        const c = mmiColor(field[k]);
        d.set([c[0], c[1], c[2], 210], k * 4);
      }
    } else if (kind === "wildfire") {
      for (let k = 0; k < nx * ny; k++) {
        if (field[k] === nodata || field[k] > t) continue;
        const c = fireColor(Math.min(1, (t - field[k]) / 8));
        d.set([c[0], c[1], c[2], 235], k * 4);
      }
    } else if (kind === "cyclone") {
      for (let k = 0; k < nx * ny; k++) {
        if (!(prep.arrival[k] >= 0) || prep.arrival[k] > t) continue;
        const c = windColor(field[k]);
        d.set([c[0], c[1], c[2], 220], k * 4);
      }
    } else if (kind === "tsunami") {
      for (let k = 0; k < nx * ny; k++) {
        if (field[k] === nodata || field[k] > t) continue;
        const age = Math.min(1, (t - field[k]) / Math.max(result.timeline.end * 0.5, 1));
        const c = waveColor(age);
        d.set([c[0], c[1], c[2], 235 - 110 * age], k * 4);
      }
    } else {
      const max = result.timeline.end;
      for (let k = 0; k < nx * ny; k++) {
        if (field[k] === nodata || field[k] > t) continue;
        const depth = Math.min(1, (t - field[k]) / Math.max(max * 0.6, 0.5));
        const c = waterColor(depth);
        d.set([c[0], c[1], c[2], 70 + 160 * depth], k * 4);
      }
    }
    const tmp = document.createElement("canvas");
    tmp.width = nx; tmp.height = ny;
    tmp.getContext("2d").putImageData(img, 0, 0);
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(tmp, 0, 0, S, S);
    // Origin marker
    ctx.strokeStyle = "#fff"; ctx.lineWidth = 1.5;
    const g = result.grid;
    const ox = ((result.params.lon - g.west) / (g.east - g.west)) * S;
    const oy = ((g.north - result.params.lat) / (g.north - g.south)) * S;
    if (kind === "cyclone") {
      // The track instead of an origin
      const X = (lon) => ((lon - g.west) / (g.east - g.west)) * S, Y = (lat) => ((g.north - lat) / (g.north - g.south)) * S;
      ctx.beginPath();
      result.track.forEach((p, i) => (i ? ctx.lineTo(X(p.lon), Y(p.lat)) : ctx.moveTo(X(p.lon), Y(p.lat))));
      ctx.stroke();
    } else {
      ctx.beginPath(); ctx.arc(ox, oy, 7, 0, Math.PI * 2); ctx.stroke();
    }
  };

  const hazardLabel = { earthquake: "Shaking", wildfire: "Fire spread", flood: "Water", cyclone: "Wind", tsunami: "Wave" }[kind];
  const planes = [
    { label: "Relief", draw: drawRelief, deps: [prep], solid: true },
    { label: "Elevation", draw: drawContours, deps: [lines] },
    { label: "People", draw: drawPeople, deps: [places] },
    { label: hazardLabel, draw: drawHazard, deps: [prep, t] },
  ];

  return (
    <div style={{ position: "absolute", inset: 0, display: "flex", alignItems: "center", justifyContent: "center",
                  perspective: 2200, overflow: "hidden",
                  background: "radial-gradient(ellipse at 50% 60%, #1d4170 0%, #0f2747 70%)" }}>
      <div style={{ position: "relative", width: S, height: S, transformStyle: "preserve-3d",
                    transform: "translateY(60px) rotateX(58deg) rotateZ(-36deg)" }}>
        {planes.map((p, i) => <Plane key={p.label} index={i} explode={explode} {...p} />)}
        {/* Leader lines through every plane for the largest places */}
        {tagged.map((p) => (
          <div key={p.name} style={{
            position: "absolute", left: p.x, top: p.y, width: 1, height: explode ? GAP * 3 + 70 : 0,
            background: "rgba(255,255,255,0.7)", transformOrigin: "top left",
            transform: "rotateX(90deg)", transition: "height 1.1s cubic-bezier(.2,.8,.2,1)",
          }} />
        ))}
      </div>
    </div>
  );
}

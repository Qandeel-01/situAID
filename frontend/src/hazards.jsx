import React, { useCallback, useEffect, useMemo, useState } from "react";
import { ImpactPanel } from "./impact.jsx";
import { Icon } from "./ui/icons.jsx";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";

// Hazard type is carried by the icon; colour carries the GDACS alert level only,
// so six types never depend on six hard-to-separate colours.
export const HAZARD_META = {
  earthquake: { label: "Earthquakes", one: "Earthquake" },
  cyclone:    { label: "Cyclones", one: "Cyclone" },
  flood:      { label: "Floods", one: "Flood" },
  volcano:    { label: "Volcanoes", one: "Volcano" },
  drought:    { label: "Droughts", one: "Drought" },
  wildfire:   { label: "Wildfires (GDACS)", one: "Wildfire" },
};
export const HAZARD_ORDER = ["earthquake", "cyclone", "flood", "volcano", "drought", "wildfire"];

// Status palette (fixed): GDACS Green / Orange / Red, plus "no alert level"
export const ALERT_META = {
  red:    { color: "#dc3c3d", label: "Red alert" },
  orange: { color: "#f18a59", label: "Orange alert" },
  green:  { color: "#0aac23", label: "Green alert" },
  none:   { color: "#9c9c9c", label: "No alert level" },
};
export const alertMeta = (level) => ALERT_META[level] || ALERT_META.none;

export function HazardIcon({ hazard, size = 16, style }) {
  return <Icon name={hazard in HAZARD_META ? hazard : "target"} size={size} style={style} />;
}

/**
 * Live: poll GET /hazards (USGS + GDACS) every 5 minutes. FIRMS fires have their own layer.
 * With a period ({start, end} as YYYY-MM-DD): the archive for that period, most severe first.
 */
export function useHazards(period = null) {
  const [features, setFeatures] = useState([]);
  const [error, setError] = useState(null);
  const start = period?.start, end = period?.end;

  const load = useCallback(async () => {
    try {
      const url = start
        ? `${API}/history/events?start=${start}&end=${end}&limit=3000`
        : `${API}/hazards?days=7&include_fires=false&footprints=true`;
      const res = await fetch(url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setFeatures(data.features || []);
      setError(null);
    } catch (e) {
      setError(e.message);
    }
  }, [start, end]);

  useEffect(() => {
    load();
    if (start) return undefined;          // the archive doesn't change; no polling
    const id = setInterval(load, 5 * 60 * 1000);
    return () => clearInterval(id);
  }, [load, start]);

  return { features, error, reload: load };
}

function fmtDate(iso) {
  return iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "—";
}

export function HazardPopup({ p, onSimulate, onZone }) {
  const a = alertMeta(p.alert_level);
  const canSim = ["earthquake", "flood", "wildfire", "cyclone"].includes(p.hazard);
  // Big shallow earthquakes can be tsunamigenic: offer the tsunami run too
  const canTsunami = p.hazard === "earthquake" && Number(p.magnitude ?? p.severity) >= 6.5 && Number(p.depth_km ?? 10) <= 100;
  return (
    <div style={{ minWidth: 260, maxWidth: 320, fontSize: 12.5, lineHeight: 1.55 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 6 }}>
        <span style={{ color: a.color, display: "flex" }}><HazardIcon hazard={p.hazard} size={18} /></span>
        <span className="eyebrow" style={{ color: a.color }}>{a.label}</span>
      </div>
      <div style={{ fontWeight: 600, fontSize: 14, marginBottom: 4, paddingRight: 14 }}>{p.title}</div>
      {p.severity_text && <div style={{ color: "var(--text-2)" }}>{p.severity_text}</div>}
      {p.tsunami ? <div style={{ color: "var(--orange)" }}>Tsunami flag set</div> : null}
      <div style={{ color: "var(--text-2)", marginTop: 6 }}>
        {(p.place || p.country) && <div>{p.place || p.country}</div>}
        <div>Started {fmtDate(p.started_at)} · {p.source === "usgs" ? "USGS" : "GDACS"}</div>
      </div>
      {p.id != null && p.source !== "firms" && <ImpactPanel kind="hazard" id={p.id} onZone={onZone} />}
      <div style={{ display: "flex", gap: 6, marginTop: 10 }}>
        {canSim && onSimulate && (
          <button className="pill accent" onClick={() => onSimulate(p)}>
            <Icon name="simulate" size={14} /> Simulate
          </button>
        )}
        {canTsunami && onSimulate && (
          <button className="pill" onClick={() => onSimulate({ ...p, simKind: "tsunami" })}>
            <Icon name="tsunami" size={14} /> Tsunami
          </button>
        )}
        {p.url && <a className="pill" href={p.url} target="_blank" rel="noreferrer" style={{ textDecoration: "none" }}>Report ↗</a>}
      </div>
    </div>
  );
}

// ── Time slider: browse the archive month by month on the map ────────────────

const monthStart = (i, y0) => new Date(Date.UTC(y0, i, 1)).toISOString().slice(0, 10);
const monthLabel = (iso) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, { month: "long", year: "numeric", timeZone: "UTC" });

/**
 * One position per month from the archive's first year to now, plus "Live" at the
 * right end. Dragging updates the label at once and loads the month 350 ms after
 * the thumb stops, so the map isn't refetched for every month passed on the way.
 */
export function TimeSlider({ period, onChange, startYear = 2015, style, tourId }) {
  const now = new Date();
  const live = (now.getUTCFullYear() - startYear) * 12 + now.getUTCMonth() + 1;
  const fromPeriod = useMemo(() => {
    if (!period?.start) return live;
    const d = new Date(`${period.start}T00:00:00Z`);
    return Math.min(live, Math.max(0, (d.getUTCFullYear() - startYear) * 12 + d.getUTCMonth()));
  }, [period?.start, startYear, live]);
  const [value, setValue] = useState(fromPeriod);
  useEffect(() => setValue(fromPeriod), [fromPeriod]);

  useEffect(() => {
    if (value === fromPeriod) return undefined;
    const id = setTimeout(() => {
      if (value >= live) onChange(null);
      else onChange({ start: monthStart(value, startYear), end: monthStart(value + 1, startYear),
                      label: monthLabel(monthStart(value, startYear)) });
    }, 350);
    return () => clearTimeout(id);
  }, [value]);   // eslint-disable-line react-hooks/exhaustive-deps

  const isMonth = value < live;
  const label = isMonth ? monthLabel(monthStart(value, startYear)) : "Live";
  const years = now.getUTCFullYear() - startYear;
  const ticks = Math.min(5, years);
  return (
    <div className="glass" data-tour={tourId} style={{ padding: "10px 14px 8px", ...style }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
        {isMonth ? <Icon name="history" size={15} style={{ color: "var(--text-2)" }} /> : <span className="live-dot" />}
        <span style={{ fontWeight: 600, fontSize: 13 }} aria-live="polite">{label}</span>
        <span style={{ color: "var(--text-3)", fontSize: 11.5 }}>{isMonth ? "archive · whole month" : "last 7 days"}</span>
        <span style={{ marginLeft: "auto", display: "flex", gap: 4 }}>
          <button className="pill icon" aria-label="Previous month" disabled={value <= 0}
                  onClick={() => setValue((v) => Math.max(0, v - 1))}>‹</button>
          <button className="pill icon" aria-label="Next month" disabled={value >= live}
                  onClick={() => setValue((v) => Math.min(live, v + 1))}>›</button>
          <button className={`pill ${isMonth ? "" : "active"}`} onClick={() => setValue(live)}>Live</button>
        </span>
      </div>
      <input type="range" className="range" min={0} max={live} step={1} value={value}
             style={{ "--fill": `${(value / live) * 100}%`, marginTop: 4 }}
             onChange={(e) => setValue(Number(e.target.value))}
             aria-label="Month shown on the map" aria-valuetext={label} />
      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10.5, color: "var(--text-3)" }} aria-hidden="true">
        {Array.from({ length: ticks }, (_, i) => <span key={i}>{Math.round(startYear + (i * years) / ticks)}</span>)}
        <span>Now</span>
      </div>
    </div>
  );
}

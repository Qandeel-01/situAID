import React, { useEffect, useState } from "react";
import { mmiCss } from "./sim/simData.js";
import { Icon } from "./ui/icons.jsx";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";

export const fmtPeople = (n) =>
  n == null ? "—" : n >= 1e9 ? `${(n / 1e9).toFixed(1)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`
    : n >= 1e4 ? `${Math.round(n / 1e3)}k` : n.toLocaleString();

const cache = new Map();   // kind:id → result, for the session

/** People and facilities in an event's impact zone; calls onZone(geometry) once loaded. */
export function useImpact(kind, id) {
  const key = `${kind}:${id}`;
  const [state, setState] = useState(() => (cache.has(key) ? { data: cache.get(key) } : { loading: true }));
  useEffect(() => {
    if (id == null) return undefined;
    if (cache.has(key)) { setState({ data: cache.get(key) }); return undefined; }
    let live = true;
    setState({ loading: true });
    fetch(`${API}/impact/${kind}/${id}?facilities=true`)
      .then(async (r) => {
        const d = await r.json();
        if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
        cache.set(key, d);
        if (live) setState({ data: d });
      })
      .catch((e) => live && setState({ error: e.message }));
    return () => { live = false; };
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  return state;
}

// Short labels that still say what is counted (the full label is the tooltip)
const SHORT = { health: "health sites", education: "schools", emergency: "fire & police",
                power: "power plants", water: "water works", airports: "airports" };

function Facility({ icon, label, count }) {
  return (
    <div title={label} style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
      <Icon name={icon} size={14} style={{ color: "var(--accent)" }} />
      <span style={{ fontVariantNumeric: "tabular-nums", fontWeight: 600 }}>{count.toLocaleString()}</span>
      <span style={{ color: "var(--text-3)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
        {SHORT[icon] || label.toLowerCase()}
      </span>
    </div>
  );
}

export function ImpactPanel({ kind, id, onZone }) {
  const { data, loading, error } = useImpact(kind, id);
  const [more, setMore] = useState(false);
  useEffect(() => {
    if (data && onZone) onZone(data.zone.geometry);
    return () => onZone && onZone(null);
  }, [data]); // eslint-disable-line react-hooks/exhaustive-deps

  if (loading) {
    return (
      <div className="impact" style={{ display: "flex", gap: 8, alignItems: "center", color: "var(--text-2)" }}>
        <span className="spinner" /> Counting people and facilities…
        <span style={{ color: "var(--text-3)" }}>(first time up to a minute)</span>
      </div>
    );
  }
  if (error) return <div className="impact" style={{ color: "var(--text-3)" }}>Impact unavailable: {error}</div>;

  const { people: p, zone, facilities: f } = data;
  const hospitals = f?.named?.hospitals || [];
  return (
    <div className="impact">
      <div className="eyebrow" style={{ marginBottom: 6 }}>Impact</div>
      <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
        <Icon name="people" size={16} style={{ color: "var(--accent)", alignSelf: "center" }} />
        <span className="big-number" style={{ fontSize: 24 }}>{fmtPeople(p.total)}</span>
        <span style={{ color: "var(--text-2)" }}>people in the zone</span>
      </div>
      <div style={{ color: "var(--text-3)", fontSize: 11.5, marginTop: 2 }}>
        {zone.label}{zone.area_km2 ? ` · ${Math.round(zone.area_km2).toLocaleString()} km²` : ""}
      </div>
      {p.note && <div style={{ color: "var(--orange)", fontSize: 11.5, marginTop: 4 }}>{p.note}</div>}

      {p.bands && p.total > 0 && (
        <div style={{ marginTop: 8, display: "grid", gap: 3 }}>
          {p.bands.filter((b) => b.radius_km > 0).map((b) => (
            <div key={b.label} style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <span style={{ width: 34, textAlign: "center", borderRadius: 4, fontWeight: 700, fontSize: 11,
                             background: mmiCss(b.mmi), color: "#0f2747" }}>{b.label}</span>
              <span style={{ flex: 1, color: "var(--text-2)" }}>{b.words}</span>
              <span style={{ fontVariantNumeric: "tabular-nums", fontWeight: 600 }}>{fmtPeople(b.people)}</span>
            </div>
          ))}
        </div>
      )}
      {p.by_country.length > 1 && (
        <div style={{ color: "var(--text-2)", marginTop: 6, fontSize: 11.5 }}>
          {p.by_country.slice(0, 3).map((c) => `${c.name} ${fmtPeople(c.people)}`).join(" · ")}
          {p.by_country.length > 3 ? ` · +${p.by_country.length - 3} more` : ""}
        </div>
      )}

      {f?.counts && (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "5px 12px", marginTop: 10 }}>
            {f.counts.map((c) => <Facility key={c.key} icon={c.key} label={c.label} count={c.count} />)}
          </div>
          {hospitals.length > 0 && (
            <div style={{ marginTop: 8, fontSize: 11.5, color: "var(--text-2)" }}>
              <span style={{ color: "var(--text)" }}>Hospitals: </span>
              {(more ? hospitals : hospitals.slice(0, 4)).map((h) => h.name).join(", ")}
              {hospitals.length > 4 && (
                <button onClick={() => setMore((v) => !v)} style={{
                  background: "none", border: "none", color: "var(--accent)", cursor: "pointer", fontSize: 11.5, padding: "0 0 0 4px",
                }}>{more ? "less" : `+${hospitals.length - 4} more`}</button>
              )}
            </div>
          )}
        </>
      )}
      {f && !f.counts && <div style={{ color: "var(--text-3)", fontSize: 11.5, marginTop: 6 }}>{f.note}</div>}
      <div style={{ color: "var(--text-3)", fontSize: 10.5, marginTop: 8 }}>
        {p.source}{f?.counts ? " · facilities © OpenStreetMap" : ""} · people living in the zone, not casualties
      </div>
    </div>
  );
}

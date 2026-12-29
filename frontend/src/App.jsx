import React, { useCallback, useEffect, useMemo, useState } from "react";
import "./theme.css";
import Dashboard from "./Dashboard.jsx";
import History from "./History.jsx";
import { HAZARD_META, HAZARD_ORDER, HazardIcon, TimeSlider, useHazards } from "./hazards.jsx";
import ChatDock from "./live/ChatDock.jsx";
import LiveMap from "./live/LiveMap.jsx";
import SimulateView from "./sim/SimulateView.jsx";
import { Icon, Logo } from "./ui/icons.jsx";
import Tour, { tourSeen } from "./ui/Tour.jsx";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";
const VIEWS = [
  ["live", "Live", "live"],
  ["simulate", "Simulate", "simulate"],
  ["dashboard", "Dashboard", "dashboard"],
  ["history", "History", "history"],
];

function useView() {
  const read = () => {
    const h = window.location.hash.replace("#", "");
    return VIEWS.some(([id]) => id === h) ? h : h === "map" ? "live" : "live";
  };
  const [view, setViewState] = useState(read);
  const setView = useCallback((v) => {
    setViewState(v);
    window.history.replaceState(null, "", v === "live" ? "#" : `#${v}`);
  }, []);
  return [view, setView];
}

function Rail({ view, setView, fireCount, onHelp }) {
  return (
    <nav aria-label="Views" style={{
      width: 72, flexShrink: 0, display: "flex", flexDirection: "column", alignItems: "center",
      padding: "16px 0", gap: 6, background: "var(--bg)", borderRight: "1px solid var(--line)", zIndex: 30,
    }}>
      <div style={{ marginBottom: 18 }} title="situAID"><Logo size={32} /></div>
      {VIEWS.map(([id, label, icon]) => {
        const active = view === id;
        return (
          <button key={id} data-tour={id === "simulate" ? "nav-simulate" : id === "dashboard" || id === "history" ? "nav-more" : undefined} onClick={() => setView(id)} aria-pressed={active} title={label} style={{
            width: 56, padding: "9px 0 7px", borderRadius: 12, border: "1px solid transparent", cursor: "pointer",
            background: active ? "rgba(227,195,157,0.14)" : "transparent",
            borderColor: active ? "rgba(227,195,157,0.35)" : "transparent",
            color: active ? "var(--accent)" : "var(--text-3)",
            display: "flex", flexDirection: "column", alignItems: "center", gap: 5, transition: "all .15s",
          }}>
            <Icon name={icon} size={20} />
            <span style={{ fontSize: 10, fontWeight: 600, letterSpacing: "0.02em" }}>{label}</span>
          </button>
        );
      })}
      <button onClick={onHelp} title="Guided tour" aria-label="Open the guided tour" data-tour="help" style={{
        marginTop: "auto", marginBottom: 14, width: 34, height: 34, borderRadius: "50%", cursor: "pointer",
        border: "1px solid var(--line-2)", background: "var(--panel-hi)", color: "var(--text-2)",
        fontFamily: "var(--display)", fontWeight: 700, fontSize: 15,
      }}>?</button>
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 6 }}
           title={`${fireCount} satellite fire detections in the last 48 h`}>
        <span className="live-dot" />
        <span style={{ fontSize: 9.5, color: "var(--text-3)", letterSpacing: "0.08em" }}>LIVE</span>
      </div>
    </nav>
  );
}

function Kpi({ value, unit, label }) {
  return (
    <div>
      <div className="big-number" style={{ fontSize: 34 }}>{value}{unit && <small>{unit}</small>}</div>
      <div className="eyebrow" style={{ marginTop: 6 }}>{label}</div>
    </div>
  );
}

export default function App() {
  const [view, setView] = useView();
  const [tourOpen, setTourOpen] = useState(() => !tourSeen());

  // ── Live data ──
  // Fires are served as vector tiles; this holds the counts and a version that refreshes them
  const [fireInfo, setFireInfo] = useState({ detections: 0, fires: 0, area: "world", v: 0 });
  const [mapPeriod, setMapPeriod] = useState(null);
  const [historyStartYear, setHistoryStartYear] = useState(2015);
  const { features: hazards } = useHazards(mapPeriod);
  const [hazardVisible, setHazardVisible] = useState({
    earthquake: true, cyclone: true, flood: true, volcano: true, drought: true, wildfire: false,
  });
  const [showFires, setShowFires] = useState(true);
  const [basemap, setBasemap] = useState("dark");
  const [terrain3d, setTerrain3d] = useState(false);
  const [flyTarget, setFlyTarget] = useState(null);

  useEffect(() => {
    fetch(`${API}/health`).then((r) => r.json())
      .then((h) => h.history?.start_year && setHistoryStartYear(h.history.start_year)).catch(() => {});
  }, []);

  const fetchFires = useCallback(async () => {
    try {
      const res = await fetch(`${API}/fires/summary?hours=48`);
      if (res.ok) setFireInfo({ ...(await res.json()), v: Date.now() });
    } catch { /* keep the last counts */ }
  }, []);
  useEffect(() => {
    fetchFires();
    const id = setInterval(fetchFires, 5 * 60 * 1000);
    return () => clearInterval(id);
  }, [fetchFires]);

  // ── Alerts ──
  const [alerts, setAlerts] = useState([]);
  const [alertsLoading, setAlertsLoading] = useState(false);
  useEffect(() => {
    const load = async () => {
      setAlertsLoading(true);
      try {
        const res = await fetch(`${API}/alerts`);
        if (res.ok) setAlerts((await res.json()).alerts || []);
      } catch { /* ignore */ } finally { setAlertsLoading(false); }
    };
    load();
    const id = setInterval(load, 60 * 1000);
    return () => clearInterval(id);
  }, []);

  // ── Chat ──
  const [messages, setMessages] = useState([]);
  const [thinking, setThinking] = useState(false);
  const [agentLayers, setAgentLayers] = useState([]);
  const [dockOpen, setDockOpen] = useState(() => window.innerWidth > 1280);
  const [dockTab, setDockTab] = useState("chat");
  const handleSend = useCallback(async (text) => {
    const next = [...messages, { role: "user", text }];
    setMessages(next);
    setThinking(true);
    try {
      const res = await fetch(`${API}/chat`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text, history: next.slice(0, -1).map((m) => ({ role: m.role, content: m.text })) }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const layers = data.map_layers ?? [];
      setMessages((prev) => [...prev, { role: "assistant", text: data.answer, layers }]);
      if (layers.length) setAgentLayers(layers);
    } catch (e) {
      setMessages((prev) => [...prev, { role: "assistant", text: `Error: ${e.message}`, layers: [] }]);
    } finally {
      setThinking(false);
    }
  }, [messages]);

  // ── Navigation between views ──
  const [simRequest, setSimRequest] = useState(null);
  const [simMounted, setSimMounted] = useState(view === "simulate");
  useEffect(() => { if (view === "simulate") setSimMounted(true); }, [view]);

  const focus = useCallback((target) => {
    if (target?.lat == null) return;
    setView("live");
    setFlyTarget({ ...target, at: Date.now() });
  }, [setView]);
  const showPeriod = useCallback((period) => {
    setMapPeriod(period);
    if (period?.hazard) setHazardVisible((v) => ({ ...v, [period.hazard]: true }));
    setView("live");
  }, [setView]);
  const focusEvent = useCallback((f) => {
    const p = f.properties;
    const d = new Date(p.started_at);
    const start = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1));
    const end = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1));
    setMapPeriod({ start: start.toISOString().slice(0, 10), end: end.toISOString().slice(0, 10),
                   label: start.toLocaleDateString(undefined, { month: "long", year: "numeric", timeZone: "UTC" }) });
    setHazardVisible((v) => ({ ...v, [p.hazard]: true }));
    const [lon, lat] = f.geometry.coordinates;
    focus({ lat, lon, zoom: 7 });
  }, [focus]);
  const simulate = useCallback((p, at) => {
    if (p.simKind === "tsunami") {
      setSimRequest({ kind: "tsunami", at: Date.now(), params: { lat: at.lat, lon: at.lon,
        magnitude: Math.max(6.5, Number(p.magnitude ?? p.severity ?? 8)), depth_km: Number(p.depth_km ?? 20), hours: 8 } });
      setView("simulate");
      return;
    }
    if (p.hazard === "cyclone") {
      setSimRequest({ kind: "cyclone", at: Date.now(),
                      params: { mode: "storm", hazard_id: p.id, title: String(p.title || "").replace("Tropical Cyclone ", "") } });
      setView("simulate");
      return;
    }
    const kind = p.hazard === "earthquake" ? "earthquake" : p.hazard === "flood" ? "flood" : "wildfire";
    const params = { lat: at.lat, lon: at.lon };
    if (kind === "earthquake") Object.assign(params, { magnitude: Number(p.magnitude ?? p.severity ?? 6.5), depth_km: Number(p.depth_km ?? 10) });
    if (kind === "flood") Object.assign(params, { max_rise_m: 6 });
    if (kind === "wildfire") Object.assign(params, { hours: 24, fuel: "forest" });
    setSimRequest({ kind, params, at: Date.now() });
    setView("simulate");
  }, [setView]);

  // ── Headline numbers ──
  const counts = useMemo(() => {
    const c = {};
    for (const f of hazards) c[f.properties.hazard] = (c[f.properties.hazard] || 0) + 1;
    return c;
  }, [hazards]);
  const major = hazards.filter((f) => ["orange", "red"].includes(f.properties.alert_level)).length;

  return (
    <div style={{ display: "flex", height: "100vh", width: "100vw", overflow: "hidden", background: "var(--bg)" }}>
      <Rail view={view} setView={setView} fireCount={fireInfo.detections} onHelp={() => setTourOpen(true)} />
      <main style={{ position: "relative", flex: 1, overflow: "hidden" }}>
        {/* Live map stays mounted so it keeps its view and layers */}
        <div data-tour="map" style={{ position: "absolute", inset: 0, visibility: view === "live" ? "visible" : "hidden" }}>
          <LiveMap hazards={hazards} hazardVisible={hazardVisible} fireTiles={`${API}/tiles/fires/{z}/{x}/{y}.pbf?hours=48&v=${fireInfo.v}`} showFires={showFires && !mapPeriod}
                   agentLayers={agentLayers} flyTarget={flyTarget} basemap={basemap} terrain3d={terrain3d}
                   onSimulate={simulate} />

          {/* Headline */}
          <div className="glass" data-tour="kpis" style={{ position: "absolute", top: 16, left: 16, zIndex: 10,
                        padding: "16px 22px 18px", pointerEvents: "none" }}>
            <div className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 8, color: "var(--accent)" }}>
              {mapPeriod ? <Icon name="history" size={13} /> : <span className="live-dot" />}
              {mapPeriod ? `Archive · ${mapPeriod.label}` : "Live · worldwide"}
            </div>
            <div className="big-number" style={{ fontSize: 26, margin: "8px 0 16px" }}>
              {mapPeriod ? "What happened" : "Global situation"}
            </div>
            <div style={{ display: "flex", gap: 30 }}>
              <Kpi value={major} label="Orange / Red" />
              <Kpi value={counts.earthquake || 0} label={mapPeriod ? "Earthquakes M5+" : "Earthquakes · 7 d"} />
              <Kpi value={(counts.cyclone || 0) + (counts.flood || 0)} label="Cyclones & floods" />
              {!mapPeriod && <Kpi value={fireInfo.detections.toLocaleString()} label={`Fire detections · 48 h${fireInfo.area === "world" ? " · world" : ""}`} />}
            </div>
          </div>

          {/* Layers */}
          <div className="glass" data-tour="layers" style={{ position: "absolute", left: 16, bottom: 16, width: 248, padding: 12, zIndex: 10 }}>
            <div className="eyebrow" style={{ padding: "2px 4px 8px" }}>Layers</div>
            {HAZARD_ORDER.map((h) => (
              <button key={h} className="chip-toggle" aria-pressed={!!hazardVisible[h]}
                      onClick={() => setHazardVisible((v) => ({ ...v, [h]: !v[h] }))}>
                <HazardIcon hazard={h} size={16} /> {HAZARD_META[h].label}
                <span className="count">{counts[h] || 0}</span>
              </button>
            ))}
            <button className="chip-toggle" aria-pressed={showFires && !mapPeriod} disabled={!!mapPeriod}
                    onClick={() => setShowFires((v) => !v)}>
              <span className="dot" style={{ background: "var(--fire)", boxShadow: "0 0 10px var(--fire)" }} />
              Satellite fires <span className="count">{mapPeriod ? "live only" : fireInfo.detections.toLocaleString()}</span>
            </button>
            <div style={{ display: "flex", gap: 4, marginTop: 10, flexWrap: "wrap" }}>
              <button className={`pill ${basemap === "dark" ? "active" : ""}`} onClick={() => setBasemap("dark")}>Relief</button>
              <button className={`pill ${basemap === "satellite" ? "active" : ""}`} onClick={() => setBasemap("satellite")}>Satellite</button>
              <button className={`pill ${terrain3d ? "active" : ""}`} onClick={() => setTerrain3d((v) => !v)} title="3D terrain (tilt with right-drag)">
                <Icon name="mountain" size={13} /> 3D
              </button>
            </div>
          </div>

          <TimeSlider tourId="timeslider" period={mapPeriod} onChange={setMapPeriod} startYear={historyStartYear}
                      style={{ position: "absolute", left: "50%", transform: "translateX(-50%)", bottom: 16,
                               width: "min(560px, calc(100% - 700px))", minWidth: 380, zIndex: 10 }} />

          {!dockOpen && (
            <button className="pill accent" data-tour="chat" style={{ position: "absolute", top: 20, right: 20, zIndex: 20, height: 36 }}
                    onClick={() => setDockOpen(true)}>
              <Icon name="chat" size={15} /> Ask situAID {alerts.length > 0 && <span style={{ opacity: 0.7 }}>· {alerts.length} alerts</span>}
            </button>
          )}
          <ChatDock open={dockOpen} onClose={() => setDockOpen(false)} tab={dockTab} setTab={setDockTab}
                    messages={messages} onSend={handleSend} thinking={thinking}
                    alerts={alerts} alertsLoading={alertsLoading} />
        </div>

        {simMounted && (
          <div style={{ position: "absolute", inset: 0, display: view === "simulate" ? "block" : "none" }}>
            <SimulateView request={simRequest} />
          </div>
        )}
        {view === "dashboard" && <Dashboard onFocusFire={(f) => { setMapPeriod(null); focus({ ...f, zoom: 9 }); }} />}
        {view === "history" && <History onFocusEvent={focusEvent} onShowPeriod={showPeriod} />}
      </main>
      <Tour open={tourOpen} onClose={() => setTourOpen(false)} setView={setView}
            onTrySimulation={() => setView("simulate")} />
    </div>
  );
}

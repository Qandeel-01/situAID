import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  MapContainer,
  TileLayer,
  CircleMarker,
  GeoJSON,
  Popup,
  useMap,
} from "react-leaflet";
import L from "leaflet";
import "leaflet/dist/leaflet.css";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";

// ── Color helpers ─────────────────────────────────────────────────────────────

function frpColor(frp) {
  if (!frp || frp < 10) return "#ffe066";
  if (frp < 50) return "#ff8800";
  if (frp < 150) return "#ff3300";
  return "#990000";
}
function frpRadius(frp) {
  if (!frp || frp < 10) return 5;
  if (frp < 50) return 7;
  if (frp < 150) return 9;
  return 12;
}

// ── GeoJSON layer style by hazard type ───────────────────────────────────────

function layerStyle(styleSpec) {
  return (feature) => {
    const type = styleSpec?.type || feature?.properties?.hazard;
    if (type === "flood") {
      return {
        fillColor: "#1E90FF",
        fillOpacity: 0.35,
        color: "#005BBB",
        weight: 1.5,
      };
    }
    return {
      fillColor: "#4488ff",
      fillOpacity: 0.18,
      color: "#2266dd",
      weight: 2,
      dashArray: "5 4",
    };
  };
}

// ── Map child: fit bounds whenever agent layers change ────────────────────────

function BoundsController({ agentLayers }) {
  const map = useMap();
  useEffect(() => {
    if (!agentLayers.length) return;
    const all = agentLayers.flatMap((l) => l.geojson?.features ?? []);
    if (!all.length) return;
    const bounds = L.geoJSON({ type: "FeatureCollection", features: all }).getBounds();
    if (bounds.isValid()) map.fitBounds(bounds, { padding: [50, 50] });
  }, [agentLayers, map]);
  return null;
}

// ── Legend ────────────────────────────────────────────────────────────────────

function Legend({ showFire, onToggleFire, showFlood, onToggleFlood, hasFlood }) {
  const fireItems = [
    { color: "#ffe066", label: "< 10 MW" },
    { color: "#ff8800", label: "10–50 MW" },
    { color: "#ff3300", label: "50–150 MW" },
    { color: "#990000", label: "> 150 MW" },
  ];
  return (
    <div style={S.legend}>
      <div style={S.legendSectionHead}>
        <span style={S.legendTitle}>Fire (FRP)</span>
        <label style={S.legendToggle}>
          <input
            type="checkbox"
            checked={showFire}
            onChange={(e) => onToggleFire(e.target.checked)}
          />
          show
        </label>
      </div>
      {fireItems.map((it) => (
        <div key={it.label} style={S.legendRow}>
          <span style={{ ...S.legendDot, background: it.color }} />
          <span style={S.legendLabel}>{it.label}</span>
        </div>
      ))}

      {hasFlood && (
        <>
          <div style={{ ...S.legendSectionHead, marginTop: 10 }}>
            <span style={S.legendTitle}>Flood extent</span>
            <label style={S.legendToggle}>
              <input
                type="checkbox"
                checked={showFlood}
                onChange={(e) => onToggleFlood(e.target.checked)}
              />
              show
            </label>
          </div>
          <div style={S.legendRow}>
            <span
              style={{
                ...S.legendDot,
                background: "rgba(30,144,255,0.5)",
                border: "1.5px solid #005BBB",
                borderRadius: 2,
              }}
            />
            <span style={S.legendLabel}>SAR-detected water</span>
          </div>
        </>
      )}
    </div>
  );
}

// ── Chat content ──────────────────────────────────────────────────────────────

function ChatContent({ messages, onSend, thinking }) {
  const [input, setInput] = useState("");
  const bottomRef = useRef(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, thinking]);

  const submit = () => {
    const msg = input.trim();
    if (!msg || thinking) return;
    setInput("");
    onSend(msg);
  };

  return (
    <>
      <div style={S.panelHeader}>
        <div style={S.panelTitle}>Ask GeoSentinel</div>
        <div style={S.panelHint}>
          Try: "Map the flooding near Nowshera at the end of August 2025"
        </div>
      </div>

      <div style={S.messageList}>
        {messages.length === 0 && !thinking && (
          <div style={S.emptyState}>
            Ask about active fires, flood events, or population exposure.
          </div>
        )}

        {messages.map((msg, i) => (
          <div
            key={i}
            style={{
              ...S.message,
              ...(msg.role === "user" ? S.userMsg : S.assistantMsg),
            }}
          >
            <div style={S.msgRole}>{msg.role === "user" ? "You" : "GeoSentinel"}</div>
            <div style={S.msgText}>{msg.text}</div>
            {msg.role === "assistant" && msg.layers?.length > 0 && (
              <div style={S.mapTag}>
                📍 {msg.layers.length} layer{msg.layers.length > 1 ? "s" : ""} added to map
              </div>
            )}
          </div>
        ))}

        {thinking && (
          <div style={{ ...S.message, ...S.assistantMsg }}>
            <div style={S.msgRole}>GeoSentinel</div>
            <div style={{ display: "flex", gap: 5, padding: "4px 0" }}>
              {[0, 1, 2].map((i) => (
                <span
                  key={i}
                  style={{
                    width: 7,
                    height: 7,
                    borderRadius: "50%",
                    background: "#666",
                    display: "inline-block",
                    animation: `bounce 1.2s ${i * 0.2}s infinite ease-in-out`,
                  }}
                />
              ))}
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      <div style={S.inputArea}>
        <input
          id="chat-input"
          name="chat-input"
          style={S.input}
          value={input}
          placeholder="Ask about fires, floods, risk…"
          disabled={thinking}
          autoComplete="off"
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && submit()}
        />
        <button
          style={{ ...S.sendBtn, opacity: !input.trim() || thinking ? 0.5 : 1 }}
          disabled={!input.trim() || thinking}
          onClick={submit}
        >
          {thinking ? "…" : "Send"}
        </button>
      </div>
    </>
  );
}

// ── Alerts feed ───────────────────────────────────────────────────────────────

function AlertsFeed({ alerts, loading }) {
  if (loading && !alerts.length) {
    return <div style={{ ...S.emptyState, flex: 1 }}>Loading alerts…</div>;
  }
  if (!alerts.length) {
    return (
      <div style={{ ...S.emptyState, flex: 1 }}>
        No alerts yet. Alerts fire when FRP ≥ ALERT_FRP_MIN or flood area ≥ ALERT_FLOOD_KM2_MIN.
      </div>
    );
  }
  return (
    <div style={{ ...S.messageList, flex: 1 }}>
      {alerts.map((a) => (
        <div key={a.id} style={S.alertCard}>
          <div style={S.alertCardHeader}>
            <span style={S.alertIcon}>{a.hazard === "fire" ? "🔥" : "🌊"}</span>
            <span style={S.alertHazardLabel}>
              {a.hazard === "fire" ? "Fire Alert" : "Flood Alert"}
            </span>
            <span style={S.alertChannel}>{a.channel}</span>
          </div>
          <div style={S.alertMessage}>{a.message}</div>
          <div style={S.alertTime}>
            {a.sent_at ? new Date(a.sent_at).toLocaleString() : "—"}
          </div>
        </div>
      ))}
    </div>
  );
}

// ── Root app ──────────────────────────────────────────────────────────────────

export default function App() {
  const [fireFeatures, setFireFeatures] = useState([]);
  const [fireLoading, setFireLoading] = useState(false);
  const [lastFetched, setLastFetched]  = useState("—");

  const [showFireLayer, setShowFireLayer]   = useState(true);
  const [showFloodLayers, setShowFloodLayers] = useState(true);

  const [agentLayers, setAgentLayers] = useState([]);
  const [agentLayerKey, setAgentLayerKey] = useState(0);
  const [messages, setMessages] = useState([]);
  const [thinking, setThinking] = useState(false);

  const [activeTab, setActiveTab] = useState("chat");
  const [alerts, setAlerts] = useState([]);
  const [alertsLoading, setAlertsLoading] = useState(false);

  // ── Fetch FIRMS fires ──

  const fetchFires = useCallback(async () => {
    setFireLoading(true);
    try {
      const res = await fetch(`${API}/events?hazard=fire&hours=48`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setFireFeatures(data.features || []);
      setLastFetched(new Date().toLocaleTimeString());
    } catch (e) {
      console.error("fetchFires:", e);
    } finally {
      setFireLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchFires();
    const id = setInterval(fetchFires, 5 * 60 * 1000);
    return () => clearInterval(id);
  }, [fetchFires]);

  // ── Fetch alerts ──

  const fetchAlerts = useCallback(async () => {
    setAlertsLoading(true);
    try {
      const res = await fetch(`${API}/alerts`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setAlerts(data.alerts || []);
    } catch (e) {
      console.error("fetchAlerts:", e);
    } finally {
      setAlertsLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAlerts();
    const id = setInterval(fetchAlerts, 60 * 1000);
    return () => clearInterval(id);
  }, [fetchAlerts]);

  // ── Chat / agent ──

  const handleSend = useCallback(
    async (text) => {
      const next = [...messages, { role: "user", text }];
      setMessages(next);
      setThinking(true);

      const history = next.slice(0, -1).map((m) => ({
        role: m.role,
        content: m.text,
      }));

      try {
        const res = await fetch(`${API}/chat`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ message: text, history }),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const layers = data.map_layers ?? [];

        setMessages((prev) => [
          ...prev,
          { role: "assistant", text: data.answer, layers },
        ]);

        if (layers.length) {
          setAgentLayers(layers);
          setAgentLayerKey((k) => k + 1);
        }
      } catch (e) {
        setMessages((prev) => [
          ...prev,
          { role: "assistant", text: `Error: ${e.message}`, layers: [] },
        ]);
      } finally {
        setThinking(false);
      }
    },
    [messages]
  );

  const floodLayers    = agentLayers.filter((l) => l.style?.type === "flood");
  const nonFloodLayers = agentLayers.filter((l) => l.style?.type !== "flood");
  const hasFlood       = floodLayers.length > 0;

  const statusText = fireLoading
    ? "Loading…"
    : `${fireFeatures.length} fire detections · ${lastFetched}`;

  return (
    <div style={S.root}>
      {/* ── Header ── */}
      <div style={S.header}>
        <span style={S.logo}>situAID</span>
        <span style={S.statusText}>{statusText}</span>
        <button
          style={{ ...S.headerBtn, marginLeft: "auto" }}
          onClick={fetchFires}
          disabled={fireLoading}
        >
          Refresh
        </button>
      </div>

      {/* ── Body: map + right panel ── */}
      <div style={S.body}>
        {/* ── Map pane ── */}
        <div style={S.mapPane}>
          <MapContainer center={[30, 0]} zoom={3} style={S.map} zoomControl>
            <TileLayer
              url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
              attribution="Tiles &copy; Esri"
              maxZoom={19}
            />

            {showFireLayer &&
              fireFeatures.map((f) => {
                const { id, frp, confidence, source, detected_at } = f.properties;
                const [lon, lat] = f.geometry.coordinates;
                return (
                  <CircleMarker
                    key={id}
                    center={[lat, lon]}
                    radius={frpRadius(frp)}
                    pathOptions={{
                      color: "#000",
                      weight: 0.5,
                      fillColor: frpColor(frp),
                      fillOpacity: 0.85,
                    }}
                  >
                    <Popup>
                      <div style={S.popup}>
                        <strong>🔥 Fire Detection</strong>
                        <div><b>Date:</b> {new Date(detected_at).toLocaleString()}</div>
                        <div><b>FRP:</b> {frp ? `${frp.toFixed(1)} MW` : "N/A"}</div>
                        <div><b>Confidence:</b> {confidence || "—"}</div>
                        <div><b>Sensor:</b> {source}</div>
                      </div>
                    </Popup>
                  </CircleMarker>
                );
              })}

            {nonFloodLayers.map((layer, i) => (
              <GeoJSON
                key={`${agentLayerKey}-nf-${i}`}
                data={layer.geojson}
                pointToLayer={(feature, latlng) => {
                  const frp = feature.properties?.frp;
                  return L.circleMarker(latlng, {
                    radius: frpRadius(frp),
                    fillColor: frpColor(frp),
                    color: "#fff",
                    weight: 1.5,
                    fillOpacity: 0.9,
                  });
                }}
                style={layerStyle(layer.style)}
                onEachFeature={(feature, leafletLayer) => {
                  const p = feature.properties ?? {};
                  if (p.radius_km !== undefined) {
                    leafletLayer.bindPopup(
                      `<b>Population buffer</b><br/>` +
                      `Radius: ${p.radius_km} km<br/>` +
                      `Est. population: ${p.people != null ? p.people.toLocaleString() : "N/A"}`
                    );
                  } else if (p.frp !== undefined) {
                    leafletLayer.bindPopup(
                      `<b>🔥 Fire detection</b><br/>` +
                      `${new Date(p.detected_at).toLocaleString()}<br/>` +
                      `FRP: ${p.frp != null ? `${p.frp.toFixed(1)} MW` : "N/A"} · ${p.source}`
                    );
                  }
                }}
              />
            ))}

            {showFloodLayers &&
              floodLayers.map((layer, i) => (
                <GeoJSON
                  key={`${agentLayerKey}-fl-${i}`}
                  data={layer.geojson}
                  style={layerStyle(layer.style)}
                  onEachFeature={(feature, leafletLayer) => {
                    const p = feature.properties ?? {};
                    leafletLayer.bindPopup(
                      `<b>🌊 Flood Extent</b><br/>` +
                      `Area: ~${p.area_km2} km²<br/>` +
                      `Post-event: ${p.post_date ?? "—"}<br/>` +
                      `Source: Sentinel-1 SAR (GEE)`
                    );
                  }}
                />
              ))}

            <BoundsController agentLayers={agentLayers} />
          </MapContainer>

          <Legend
            showFire={showFireLayer}
            onToggleFire={setShowFireLayer}
            showFlood={showFloodLayers}
            onToggleFlood={setShowFloodLayers}
            hasFlood={hasFlood}
          />
        </div>

        {/* ── Right panel: Chat + Alerts tabs ── */}
        <div style={S.rightPanel}>
          {/* Tab bar */}
          <div style={S.tabBar}>
            <button
              style={{ ...S.tab, ...(activeTab === "chat" ? S.tabActive : {}) }}
              onClick={() => setActiveTab("chat")}
            >
              Chat
            </button>
            <button
              style={{ ...S.tab, ...(activeTab === "alerts" ? S.tabActive : {}), position: "relative" }}
              onClick={() => setActiveTab("alerts")}
            >
              Alerts
              {alerts.length > 0 && (
                <span style={S.alertBadge}>{alerts.length}</span>
              )}
            </button>
          </div>

          {/* Tab content */}
          {activeTab === "chat" ? (
            <ChatContent
              messages={messages}
              onSend={handleSend}
              thinking={thinking}
            />
          ) : (
            <AlertsFeed alerts={alerts} loading={alertsLoading} />
          )}
        </div>
      </div>

      <style>{KEYFRAMES}</style>
    </div>
  );
}

// ── Styles ────────────────────────────────────────────────────────────────────

const KEYFRAMES = `
  @keyframes bounce {
    0%, 80%, 100% { transform: translateY(0); opacity: 0.4; }
    40% { transform: translateY(-6px); opacity: 1; }
  }
`;

const FONT    = "'Segoe UI', system-ui, sans-serif";
const BG      = "#0f0f14";
const SURFACE = "rgba(20,20,28,0.92)";
const BORDER  = "rgba(255,255,255,0.08)";
const ACCENT  = "#ff8800";

const S = {
  root: {
    height: "100vh",
    width: "100vw",
    display: "flex",
    flexDirection: "column",
    fontFamily: FONT,
    background: BG,
    overflow: "hidden",
  },

  header: {
    height: 48,
    flexShrink: 0,
    display: "flex",
    alignItems: "center",
    gap: 14,
    padding: "0 20px",
    background: SURFACE,
    backdropFilter: "blur(8px)",
    borderBottom: `1px solid ${BORDER}`,
    color: "#eee",
  },
  logo: { fontWeight: 700, fontSize: 17, letterSpacing: 1, color: ACCENT },
  statusText: { fontSize: 12, color: "#888" },
  headerBtn: {
    background: "rgba(255,255,255,0.08)",
    color: "#ccc",
    border: `1px solid ${BORDER}`,
    borderRadius: 5,
    padding: "4px 12px",
    fontSize: 12,
    cursor: "pointer",
  },

  body: { flex: 1, display: "flex", overflow: "hidden" },

  mapPane: { flex: 1, position: "relative", overflow: "hidden" },
  map: { position: "absolute", inset: 0 },

  // ── Legend
  legend: {
    position: "absolute",
    bottom: 24,
    left: 12,
    zIndex: 1000,
    background: SURFACE,
    backdropFilter: "blur(6px)",
    color: "#eee",
    borderRadius: 8,
    padding: "10px 14px",
    border: `1px solid ${BORDER}`,
    minWidth: 160,
  },
  legendSectionHead: {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    marginBottom: 7,
  },
  legendTitle: {
    fontWeight: 600,
    fontSize: 10,
    textTransform: "uppercase",
    letterSpacing: 1,
    color: "#666",
  },
  legendToggle: {
    display: "flex",
    alignItems: "center",
    gap: 4,
    fontSize: 10,
    color: "#555",
    cursor: "pointer",
  },
  legendRow: { display: "flex", alignItems: "center", gap: 8, marginBottom: 5 },
  legendDot: {
    width: 11,
    height: 11,
    borderRadius: "50%",
    border: "1px solid rgba(0,0,0,0.4)",
    flexShrink: 0,
  },
  legendLabel: { fontSize: 11 },

  // ── Right panel (wraps tabs + content)
  rightPanel: {
    width: 380,
    flexShrink: 0,
    display: "flex",
    flexDirection: "column",
    background: "#13131a",
    borderLeft: `1px solid ${BORDER}`,
  },

  // ── Tab bar
  tabBar: {
    display: "flex",
    borderBottom: `1px solid ${BORDER}`,
    flexShrink: 0,
  },
  tab: {
    flex: 1,
    padding: "10px 0",
    background: "transparent",
    border: "none",
    borderBottom: "2px solid transparent",
    color: "#555",
    fontSize: 13,
    fontWeight: 600,
    cursor: "pointer",
    fontFamily: FONT,
    transition: "color 0.15s",
  },
  tabActive: {
    color: ACCENT,
    borderBottom: `2px solid ${ACCENT}`,
  },
  alertBadge: {
    position: "absolute",
    top: 6,
    right: 24,
    background: ACCENT,
    color: "#000",
    borderRadius: 9,
    fontSize: 10,
    fontWeight: 700,
    padding: "1px 5px",
    lineHeight: 1.4,
  },

  // ── Chat panel header
  panelHeader: {
    padding: "14px 16px 10px",
    borderBottom: `1px solid ${BORDER}`,
    flexShrink: 0,
  },
  panelTitle: { fontWeight: 700, fontSize: 14, color: "#ddd", marginBottom: 4 },
  panelHint: { fontSize: 11, color: "#555", fontStyle: "italic" },

  messageList: {
    flex: 1,
    overflowY: "auto",
    padding: "12px 14px",
    display: "flex",
    flexDirection: "column",
    gap: 10,
  },
  emptyState: {
    color: "#444",
    fontSize: 13,
    textAlign: "center",
    marginTop: 40,
    lineHeight: 1.7,
    padding: "0 20px",
  },

  message: {
    padding: "10px 12px",
    borderRadius: 8,
    fontSize: 13,
    lineHeight: 1.55,
    maxWidth: "100%",
  },
  userMsg: {
    background: "rgba(255,136,0,0.12)",
    border: "1px solid rgba(255,136,0,0.2)",
    alignSelf: "flex-end",
    marginLeft: 20,
  },
  assistantMsg: {
    background: "rgba(255,255,255,0.04)",
    border: `1px solid ${BORDER}`,
    alignSelf: "flex-start",
    marginRight: 20,
  },
  msgRole: {
    fontSize: 10,
    fontWeight: 700,
    textTransform: "uppercase",
    letterSpacing: 0.8,
    color: "#555",
    marginBottom: 5,
  },
  msgText: { color: "#ccc", whiteSpace: "pre-wrap" },
  mapTag: { marginTop: 8, fontSize: 11, color: "#4488ff", fontStyle: "italic" },

  inputArea: {
    padding: "12px 14px",
    borderTop: `1px solid ${BORDER}`,
    display: "flex",
    gap: 8,
    flexShrink: 0,
  },
  input: {
    flex: 1,
    background: "rgba(255,255,255,0.06)",
    border: `1px solid ${BORDER}`,
    borderRadius: 6,
    color: "#ddd",
    fontSize: 13,
    padding: "8px 12px",
    outline: "none",
  },
  sendBtn: {
    background: ACCENT,
    color: "#000",
    border: "none",
    borderRadius: 6,
    padding: "8px 16px",
    fontWeight: 700,
    fontSize: 13,
    cursor: "pointer",
    flexShrink: 0,
  },

  // ── Alert cards
  alertCard: {
    background: "rgba(255,255,255,0.04)",
    border: `1px solid ${BORDER}`,
    borderRadius: 8,
    padding: "10px 12px",
    display: "flex",
    flexDirection: "column",
    gap: 6,
  },
  alertCardHeader: {
    display: "flex",
    alignItems: "center",
    gap: 6,
  },
  alertIcon: { fontSize: 15 },
  alertHazardLabel: {
    fontWeight: 700,
    fontSize: 12,
    color: "#ddd",
    flex: 1,
  },
  alertChannel: {
    fontSize: 10,
    color: "#555",
    background: "rgba(255,255,255,0.06)",
    borderRadius: 4,
    padding: "1px 6px",
    textTransform: "uppercase",
    letterSpacing: 0.5,
  },
  alertMessage: {
    fontSize: 12,
    color: "#aaa",
    lineHeight: 1.5,
  },
  alertTime: {
    fontSize: 10,
    color: "#555",
  },

  popup: {
    display: "flex",
    flexDirection: "column",
    gap: 3,
    fontSize: 13,
    lineHeight: 1.5,
    minWidth: 180,
  },
};

import React, { useEffect, useRef, useState } from "react";
import { HazardIcon } from "../hazards.jsx";
import { Icon } from "../ui/icons.jsx";

const SUGGESTIONS = [
  "What major disasters are happening right now?",
  "Are there more floods than usual?",
  "Worst cyclones in Bangladesh in the last 10 years",
  "Earthquakes over M6 in Turkey since 2015",
];

function Message({ m }) {
  const user = m.role === "user";
  return (
    <div className="fade-up" style={{ alignSelf: user ? "flex-end" : "stretch", maxWidth: user ? "86%" : "100%" }}>
      {!user && <div className="eyebrow" style={{ marginBottom: 6, color: "var(--accent)" }}>situAID</div>}
      <div style={{
        padding: user ? "9px 13px" : 0,
        borderRadius: 14,
        background: user ? "rgba(255,255,255,0.07)" : "transparent",
        border: user ? "1px solid var(--line)" : "none",
        color: user ? "var(--text)" : "#d8dfdc",
        fontSize: 13.2, lineHeight: 1.6, whiteSpace: "pre-wrap",
      }}>
        {m.text}
      </div>
      {!user && m.layers?.length > 0 && (
        <div style={{ marginTop: 8, display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11.5,
                      color: "var(--accent)", background: "var(--accent-dim)", borderRadius: 999, padding: "3px 10px" }}>
          <Icon name="layers" size={13} /> {m.layers.length} layer{m.layers.length > 1 ? "s" : ""} on the map
        </div>
      )}
    </div>
  );
}

function Chat({ messages, onSend, thinking }) {
  const [input, setInput] = useState("");
  const bottom = useRef(null);
  useEffect(() => { bottom.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, thinking]);
  const submit = (text) => {
    const msg = (text ?? input).trim();
    if (!msg || thinking) return;
    setInput("");
    onSend(msg);
  };
  return (
    <>
      <div style={{ flex: 1, overflowY: "auto", padding: "16px 18px", display: "flex", flexDirection: "column", gap: 18 }}>
        {messages.length === 0 && !thinking && (
          <div className="fade-up">
            <div className="big-number" style={{ fontSize: 22, lineHeight: 1.2, marginBottom: 8 }}>
              Ask about any disaster,<br />anywhere, any year.
            </div>
            <div style={{ color: "var(--text-2)", lineHeight: 1.6, marginBottom: 16 }}>
              Live USGS and GDACS feeds, satellite fires, and a worldwide archive since 2015.
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {SUGGESTIONS.map((s) => (
                <button key={s} className="chip-toggle" onClick={() => submit(s)}>
                  <Icon name="arrow" size={14} style={{ color: "var(--accent)" }} /> {s}
                </button>
              ))}
            </div>
          </div>
        )}
        {messages.map((m, i) => <Message key={i} m={m} />)}
        {thinking && (
          <div>
            <div className="eyebrow" style={{ marginBottom: 6, color: "var(--accent)" }}>situAID</div>
            <div style={{ display: "flex", gap: 5 }}>
              {[0, 1, 2].map((i) => (
                <span key={i} style={{ width: 6, height: 6, borderRadius: "50%", background: "var(--accent)",
                                       animation: `bounce 1.2s ${i * 0.18}s infinite ease-in-out` }} />
              ))}
            </div>
          </div>
        )}
        <div ref={bottom} />
      </div>
      <div style={{ padding: 12, borderTop: "1px solid var(--line)" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, background: "rgba(255,255,255,0.04)",
                      border: "1px solid var(--line)", borderRadius: 14, padding: "4px 4px 4px 14px" }}>
          <input id="chat-input" name="chat-input" autoComplete="off" value={input} disabled={thinking}
                 placeholder="Ask about any disaster, place or risk…"
                 onChange={(e) => setInput(e.target.value)} onKeyDown={(e) => e.key === "Enter" && submit()}
                 style={{ flex: 1, background: "none", border: "none", outline: "none", fontSize: 13, color: "var(--text)", height: 34 }} />
          <button className="pill accent icon" style={{ width: 34, height: 34 }} aria-label="Send"
                  disabled={!input.trim() || thinking} onClick={() => submit()}>
            <Icon name="send" size={15} />
          </button>
        </div>
      </div>
    </>
  );
}

function Alerts({ alerts, loading }) {
  if (loading && !alerts.length) return <div style={{ padding: 20, color: "var(--text-3)" }}>Loading alerts…</div>;
  if (!alerts.length) {
    return <div style={{ padding: 20, color: "var(--text-3)", lineHeight: 1.6 }}>
      No alerts yet. They are sent for Orange/Red disasters, M6+ earthquakes and large fires or floods.
    </div>;
  }
  return (
    <div style={{ flex: 1, overflowY: "auto", padding: "8px 12px" }}>
      {alerts.map((a) => (
        <div key={a.id} className="fade-up" style={{ padding: "12px 6px", borderBottom: "1px solid var(--line)" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 5 }}>
            <span style={{ color: a.hazard === "fire" ? "var(--fire)" : "var(--text-2)", display: "flex" }}>
              <HazardIcon hazard={a.hazard === "fire" ? "wildfire" : a.hazard} size={15} />
            </span>
            <span style={{ fontWeight: 600, fontSize: 12.5, textTransform: "capitalize" }}>{a.hazard || "Alert"}</span>
            <span style={{ marginLeft: "auto", color: "var(--text-3)", fontSize: 11 }}>
              {a.sent_at ? new Date(a.sent_at).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "—"}
            </span>
          </div>
          <div style={{ color: "var(--text-2)", fontSize: 12.5, lineHeight: 1.55 }}>{a.message}</div>
        </div>
      ))}
    </div>
  );
}

export default function ChatDock({ open, onClose, tab, setTab, messages, onSend, thinking, alerts, alertsLoading }) {
  if (!open) return null;
  return (
    <aside className="glass fade-up" data-tour="chat" style={{
      position: "absolute", top: 16, right: 16, bottom: 16, width: 380, zIndex: 20,
      display: "flex", flexDirection: "column", overflow: "hidden",
    }}>
      <div style={{ display: "flex", alignItems: "center", gap: 6, padding: "12px 12px 10px", borderBottom: "1px solid var(--line)" }}>
        <button className={`pill ${tab === "chat" ? "active" : ""}`} onClick={() => setTab("chat")}>
          <Icon name="chat" size={14} /> Ask situAID
        </button>
        <button className={`pill ${tab === "alerts" ? "active" : ""}`} onClick={() => setTab("alerts")}>
          <Icon name="bell" size={14} /> Alerts {alerts.length > 0 && <span style={{ opacity: 0.7 }}>{alerts.length}</span>}
        </button>
        <button className="pill icon" style={{ marginLeft: "auto" }} aria-label="Close panel" onClick={onClose}>
          <Icon name="close" size={14} />
        </button>
      </div>
      {tab === "chat"
        ? <Chat messages={messages} onSend={onSend} thinking={thinking} />
        : <Alerts alerts={alerts} loading={alertsLoading} />}
    </aside>
  );
}

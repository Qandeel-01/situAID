import React, { useCallback, useEffect, useLayoutEffect, useState } from "react";
import { HazardIcon } from "../hazards.jsx";
import { Icon, Logo } from "./icons.jsx";

const SEEN_KEY = "situaid.tour.v1";
export const tourSeen = () => { try { return localStorage.getItem(SEEN_KEY) === "1"; } catch { return true; } };
const markSeen = () => { try { localStorage.setItem(SEEN_KEY, "1"); } catch { /* private mode */ } };

const Ring = ({ color, label }) => (
  <span style={{ display: "inline-flex", alignItems: "center", gap: 6, marginRight: 12 }}>
    <span style={{ width: 12, height: 12, borderRadius: "50%", border: `2.5px solid ${color}` }} />{label}
  </span>
);

/**
 * Steps point at elements carrying data-tour="<target>". A step without a target
 * is shown as a centred card. `view` switches the app to that view first.
 */
const STEPS = [
  {
    title: "Welcome to situAID",
    body: (
      <>
        <p>A live picture of disasters around the world, plus a studio to see what a disaster
          could do somewhere before it happens.</p>
        <ul className="tour-list">
          <li><Icon name="live" size={15} /> <span><b>Live</b>: earthquakes, cyclones, floods, volcanoes, droughts and fires, as they happen</span></li>
          <li><Icon name="simulate" size={15} /> <span><b>Simulate</b>: play out an earthquake, wildfire or flood on real terrain</span></li>
          <li><Icon name="chat" size={15} /> <span><b>Ask</b>: questions in plain words, answered from the data</span></li>
        </ul>
        <p className="tour-muted">The tour takes about a minute. You can reopen it any time with the <b>?</b> button.</p>
      </>
    ),
    view: "live",
    next: "Show me around",
  },
  {
    target: "kpis", view: "live", title: "The situation at a glance",
    body: <p>Major alerts, recent earthquakes, cyclones and floods, and satellite fire detections, counted worldwide and refreshed automatically.</p>,
  },
  {
    target: "map", view: "live", title: "Reading the map", place: "center",
    body: (
      <>
        <p>Each marker is one event. The icon says <b>what</b> it is:</p>
        <div className="tour-icons">
          {["earthquake", "cyclone", "flood", "volcano", "drought", "wildfire"].map((h) => (
            <span key={h}><HazardIcon hazard={h} size={16} /> {h}</span>
          ))}
        </div>
        <p>The ring says <b>how serious</b> it is:</p>
        <div style={{ marginBottom: 6 }}>
          <Ring color="var(--red)" label="Red" /><Ring color="var(--orange)" label="Orange" /><Ring color="var(--green)" label="Green" />
        </div>
        <p className="tour-muted">Click a marker for details. Drag to spin the globe, scroll to zoom.</p>
      </>
    ),
  },
  {
    target: "layers", view: "live", title: "Choose what you see",
    body: <p>Turn each disaster type on or off, show satellite fires, or switch the map between relief, satellite and 3D terrain.</p>,
  },
  {
    target: "timeslider", view: "live", title: "Go back in time",
    body: <p>Drag the slider to any month since 2015 to see what happened then. Press <b>Live</b> to come back to now.</p>,
  },
  {
    target: "chat", view: "live", title: "Ask in plain words",
    body: <p>Try "<i>What major disasters are happening right now?</i>" or "<i>Worst cyclones in Bangladesh since 2015</i>". Answers can draw on the map.</p>,
  },
  {
    target: "nav-simulate", title: "Simulate a disaster",
    body: (
      <p>Pick a scenario, or any point on Earth, and watch shaking spread from an earthquake, a fire run with the wind
        or a river rise, with the towns it reaches. You can also open it from any marker with <b>Simulate</b>.</p>
    ),
  },
  {
    target: "nav-more", title: "Dashboard and history",
    body: <p><b>Dashboard</b> sums up what is happening now. <b>History</b> shows every year since 2015 and tells you whether this month is normal.</p>,
  },
  {
    title: "You're all set",
    body: <p>Start with the live globe, or try a ready-made simulation such as the 2023 Türkiye earthquake.</p>,
    finish: true,
  },
];

const PAD = 8;
const CARD_W = 340;

function placeCard(rect, place) {
  const vw = window.innerWidth, vh = window.innerHeight;
  if (!rect || place === "center") return { left: (vw - CARD_W) / 2, top: Math.max(24, vh / 2 - 170) };
  const clampTop = (t) => Math.min(Math.max(16, t), vh - 300);
  if (rect.right + 16 + CARD_W < vw) return { left: rect.right + 16, top: clampTop(rect.top) };
  if (rect.left - 16 - CARD_W > 0) return { left: rect.left - 16 - CARD_W, top: clampTop(rect.top) };
  const left = Math.min(Math.max(16, rect.left + rect.width / 2 - CARD_W / 2), vw - CARD_W - 16);
  return rect.top > vh / 2 ? { left, bottom: vh - rect.top + 16 } : { left, top: rect.bottom + 16 };
}

export default function Tour({ open, onClose, setView, onTrySimulation }) {
  const [i, setI] = useState(0);
  const [rect, setRect] = useState(null);
  const step = STEPS[i];

  useEffect(() => { if (open) setI(0); }, [open]);
  useEffect(() => { if (open && i > 0 && step.view) setView(step.view); }, [open, i]); // eslint-disable-line react-hooks/exhaustive-deps

  const measure = useCallback(() => {
    if (!step.target || step.place === "center") { setRect(null); return; }
    const els = [...document.querySelectorAll(`[data-tour="${step.target}"]`)];
    const el = els.find((e) => e.offsetParent !== null || e.getClientRects().length);
    const r = el?.getBoundingClientRect();
    setRect(r && r.width ? { left: r.left - PAD, top: r.top - PAD, width: r.width + PAD * 2, height: r.height + PAD * 2,
                             right: r.right + PAD, bottom: r.bottom + PAD } : null);
  }, [step]);

  useLayoutEffect(() => {
    if (!open) return undefined;
    measure();
    const t = setTimeout(measure, 120);           // after a view switch has painted
    window.addEventListener("resize", measure);
    return () => { clearTimeout(t); window.removeEventListener("resize", measure); };
  }, [open, measure]);

  const close = useCallback(() => { markSeen(); onClose(); }, [onClose]);
  const next = useCallback(() => (i < STEPS.length - 1 ? setI(i + 1) : close()), [i, close]);
  const back = useCallback(() => setI(Math.max(0, i - 1)), [i]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => {
      if (e.key === "Escape") close();
      if (e.key === "ArrowRight" || e.key === "Enter") next();
      if (e.key === "ArrowLeft") back();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, next, back, close]);

  if (!open) return null;
  const pos = placeCard(rect, step.place);
  const first = i === 0;

  return (
    <div className="tour" role="dialog" aria-modal="true" aria-labelledby="tour-title">
      {rect ? (
        <div className="tour-spot" style={{ left: rect.left, top: rect.top, width: rect.width, height: rect.height }} />
      ) : (
        <div className="tour-dim" />
      )}
      <div className="tour-card glass fade-up" key={i} style={{ ...pos, width: CARD_W }}>
        {first && <div style={{ marginBottom: 12 }}><Logo size={40} /></div>}
        {!first && !step.finish && <div className="eyebrow" style={{ color: "var(--accent)" }}>Step {i} of {STEPS.length - 2}</div>}
        <h2 id="tour-title">{step.title}</h2>
        <div className="tour-body">{step.body}</div>
        <div className="tour-foot">
          <div className="tour-dots" aria-hidden>
            {STEPS.map((_, k) => <span key={k} className={k === i ? "on" : ""} />)}
          </div>
          <div style={{ display: "flex", gap: 6 }}>
            {!step.finish && <button className="pill" onClick={close}>Skip</button>}
            {i > 0 && !step.finish && <button className="pill icon" onClick={back} aria-label="Back">‹</button>}
            {step.finish && (
              <button className="pill" onClick={() => { close(); onTrySimulation(); }}>
                <Icon name="simulate" size={14} /> Try a simulation
              </button>
            )}
            <button className="pill accent" onClick={next} autoFocus>
              {step.finish ? "Explore the map" : step.next || "Next"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { HAZARD_META, HAZARD_ORDER, HazardIcon, alertMeta } from "./hazards.jsx";
import { Card, StatusBadge, fmtInt, getJson, niceMax, styles as S, tokens as T, useWidth } from "./Dashboard.jsx";

// Validated with the dataviz palette checker on the card surface (#16161e)
const SERIES = "#338ced";
const PAST = "#5a5a66";
const SERIOUS = "#f18a59";

const THIS_YEAR = new Date().getUTCFullYear();

function presets(startYear) {
  const today = new Date();
  const iso = (d) => d.toISOString().slice(0, 10);
  const back = (months) => {
    const d = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth() - months + 1, 1));
    return iso(d);
  };
  return [
    { id: "12m", label: "Last 12 months", start: back(12), group: "month" },
    { id: "5y", label: "Last 5 years", start: back(60), group: "month" },
    { id: "all", label: `Since ${startYear}`, start: `${startYear}-01-01`, group: "year" },
  ];
}

const fmtPeriod = (p, group) =>
  group === "year"
    ? p.slice(0, 4)
    : new Date(`${p}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });

// "Mar ’24"
const fmtShortMonth = (p) =>
  `${new Date(`${p}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", timeZone: "UTC" })} ’${p.slice(2, 4)}`;

function qs(params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null && v !== "") q.set(k, v);
  return q.toString();
}

/** Every period from start to now, so months/years without events show as zero. */
function allPeriods(start, group) {
  const out = [];
  const d = new Date(`${start}T00:00:00Z`);
  d.setUTCDate(1);
  if (group === "year") d.setUTCMonth(0);
  const now = new Date();
  while (d <= now) {
    out.push(d.toISOString().slice(0, 10));
    if (group === "year") d.setUTCFullYear(d.getUTCFullYear() + 1);
    else d.setUTCMonth(d.getUTCMonth() + 1);
  }
  return out;
}

// ── Small multiple: one hazard type, count per period ──────────────────────────

function PeriodBars({ hazard, series, group, onPick }) {
  const [ref, width] = useWidth();
  const [hover, setHover] = useState(null);
  const H = 130, M = { top: 8, right: 6, bottom: 20, left: 36 };
  const innerW = Math.max(0, width - M.left - M.right);
  const innerH = H - M.top - M.bottom;
  const max = niceMax(Math.max(0, ...series.map((d) => d.count)));
  const band = series.length ? innerW / series.length : 0;
  const gap = band > 6 ? 2 : 0;                          // 2px surface gap between bars
  const barW = Math.max(1, band - gap);
  const y = (v) => innerH - (v / max) * innerH;
  const labelEvery = Math.ceil(series.length / Math.max(1, Math.floor(innerW / 56)));
  const total = series.reduce((a, d) => a + d.count, 0);

  function barPath(x, top, w) {
    const h = innerH - top;
    if (h <= 0) return "";
    const r = Math.min(4, w / 2, h);
    return `M${x},${innerH} V${top + r} Q${x},${top} ${x + r},${top} H${x + w - r} Q${x + w},${top} ${x + w},${top + r} V${innerH} Z`;
  }

  return (
    <div style={H_S.multiple}>
      <div style={H_S.multipleHead}>
        <span><HazardIcon hazard={hazard} size={14} style={{ verticalAlign: -2, marginRight: 6 }} />{HAZARD_META[hazard].label.replace(" (GDACS)", "")}</span>
        <span style={{ color: T.text2 }}>{fmtInt(total)} total</span>
      </div>
      <div ref={ref} style={{ position: "relative" }}>
        {width > 0 && (
          <svg width={width} height={H} role="img"
               aria-label={`${HAZARD_META[hazard].label} per ${group}`}>
            <g transform={`translate(${M.left},${M.top})`}>
              {[0, 0.5, 1].map((f) => (
                <g key={f}>
                  <line x1={0} x2={innerW} y1={y(f * max)} y2={y(f * max)}
                        stroke={f === 0 ? T.baseline : T.grid} />
                  <text x={-6} y={y(f * max)} dy="0.32em" textAnchor="end" style={S.axisText}>
                    {fmtInt(f * max)}
                  </text>
                </g>
              ))}
              {series.map((d, i) => (
                <g key={d.period}>
                  <path d={barPath(i * band + gap / 2, y(d.count), barW)} fill={SERIES}
                        opacity={hover != null && hover !== i ? 0.45 : 1} />
                  {i % labelEvery === 0 && (
                    <text x={i * band + band / 2} y={innerH + 14} textAnchor="middle" style={S.axisText}>
                      {group === "year" ? d.period.slice(0, 4) : fmtShortMonth(d.period)}
                    </text>
                  )}
                  <rect x={i * band} y={0} width={band} height={innerH} fill="transparent"
                        style={{ cursor: d.count ? "pointer" : "default" }}
                        onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}
                        onClick={() => d.count && onPick(d.period)} />
                </g>
              ))}
            </g>
          </svg>
        )}
        {hover != null && series[hover] && (
          <div style={{
            ...S.tooltip,
            left: Math.min(Math.max(M.left + hover * band + band / 2, 80), width - 80),
            top: M.top + y(series[hover].count) - 6,
          }}>
            <div style={S.tooltipTitle}>{fmtPeriod(series[hover].period, group)}</div>
            <div><span style={{ ...S.swatch, background: SERIES }} />{fmtInt(series[hover].count)} events</div>
            {(series[hover].orange > 0 || series[hover].red > 0) && (
              <div style={{ color: T.text2 }}>
                {series[hover].red} red · {series[hover].orange} orange alert
              </div>
            )}
            {series[hover].count > 0 && <div style={{ color: T.text2 }}>Click to see it on the map</div>}
          </div>
        )}
      </div>
    </div>
  );
}

// ── "Is this normal?" ─────────────────────────────────────────────────────────

const VERDICT = {
  high: { color: SERIOUS, icon: "▲", label: "Above normal" },
  low: { color: T.text2, icon: "▼", label: "Below normal" },
  normal: { color: T.good, icon: "●", label: "Normal" },
};

function AnomalyCard({ a }) {
  const v = VERDICT[a.status] || VERDICT.normal;
  const years = Object.keys(a.by_year).sort();
  const vals = years.map((y) => a.by_year[y]);
  const max = Math.max(1, ...vals);
  const bw = Math.max(3, Math.min(10, Math.floor(120 / Math.max(1, years.length)) - 2));
  return (
    <div style={H_S.anomaly}
         title={years.map((y) => `${y}: ${a.by_year[y]}`).join("\n")}>
      <div style={S.tileLabel}>
        <HazardIcon hazard={a.hazard} size={14} style={{ verticalAlign: -2, marginRight: 6 }} />{HAZARD_META[a.hazard].label.replace(" (GDACS)", "")}
      </div>
      <div style={{ display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: 8 }}>
        <div>
          <div style={S.tileValue}>{fmtInt(a.current)}</div>
          <div style={S.tileDetail}>
            {a.years_compared
              ? `avg ${a.average} · same 30 days, ${a.recorded_since}–${THIS_YEAR - 1}`
              : "no earlier years recorded yet"}
          </div>
        </div>
        {/* Same window in each year; this year in blue */}
        <svg width={years.length * (bw + 2)} height={34} aria-hidden="true">
          {vals.map((n, i) => {
            const h = Math.max(n ? 2 : 0, (n / max) * 32);
            return <rect key={years[i]} x={i * (bw + 2)} y={34 - h} width={bw} height={h} rx={1.5}
                         fill={years[i] === String(THIS_YEAR) ? SERIES : PAST} />;
          })}
        </svg>
      </div>
      <div style={{ marginTop: 6, fontSize: 13, fontWeight: 500 }}>
        <span style={{ color: v.color }} aria-hidden="true">{v.icon}</span> {v.label}
        {a.ratio != null && a.current > 0 && a.status !== "normal" && (
          <span style={{ color: T.text2, fontWeight: 400 }}> · {a.ratio}× average</span>
        )}
      </div>
    </div>
  );
}

// ── Most severe events ────────────────────────────────────────────────────────

function TopEvents({ features, onFocus }) {
  if (!features.length) return <div style={S.muted}>No events in this range.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table style={S.table}>
        <thead>
          <tr>
            <th style={S.th}>Event</th><th style={S.th}>Alert</th><th style={S.th}>Severity</th>
            <th style={S.th}>Where</th><th style={S.th}>Date</th>
          </tr>
        </thead>
        <tbody>
          {features.map((f) => {
            const p = f.properties;
            const a = alertMeta(p.alert_level);
            return (
              <tr key={p.id} style={S.clickRow} tabIndex={0} title="Show on the map"
                  onClick={() => onFocus(f)} onKeyDown={(e) => e.key === "Enter" && onFocus(f)}>
                <td style={{ ...S.td, whiteSpace: "normal", minWidth: 200 }}>
                  <HazardIcon hazard={p.hazard} size={14} style={{ verticalAlign: -2, marginRight: 6, color: alertMeta(p.alert_level).color }} />{p.title}
                </td>
                <td style={S.td}><span style={{ color: a.color }} aria-hidden="true">●</span> {p.alert_level || "—"}</td>
                <td style={{ ...S.td, whiteSpace: "normal" }}>{p.severity_text || "—"}</td>
                <td style={{ ...S.td, whiteSpace: "normal" }}>{p.place || p.country || "—"}</td>
                <td style={S.td}>{p.started_at?.slice(0, 10)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

export default function History({ onFocusEvent, onShowPeriod }) {
  const [status, setStatus] = useState(null);
  const startYear = status?.start_year || 2015;
  const ranges = useMemo(() => presets(startYear), [startYear]);
  const [rangeId, setRangeId] = useState("all");
  const range = ranges.find((r) => r.id === rangeId) || ranges[2];
  const [countryInput, setCountryInput] = useState("");
  const [country, setCountry] = useState("");
  const [minAlert, setMinAlert] = useState("");
  const [asTable, setAsTable] = useState(false);

  const [summary, setSummary] = useState(null);
  const [anomalies, setAnomalies] = useState([]);
  const [top, setTop] = useState([]);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const f = { start: range.start, country, min_alert: minAlert };
      const [sum, an, ev, health] = await Promise.all([
        getJson(`/history/summary?${qs({ ...f, group: range.group })}`),
        getJson(`/history/anomalies?${qs({ days: 30, country })}`),
        getJson(`/history/events?${qs({ ...f, limit: 15 })}`),
        getJson("/health"),
      ]);
      setSummary(sum);
      setAnomalies(an.anomalies || []);
      setTop(ev.features || []);
      setStatus(health.history || null);
      setError(null);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, [range.start, range.group, country, minAlert]);

  useEffect(() => { load(); }, [load]);

  // While the archive is loading, refresh the page every 20 s
  useEffect(() => {
    if (!status?.running) return;
    const id = setInterval(load, 20000);
    return () => clearInterval(id);
  }, [status?.running, load]);

  const periods = useMemo(() => allPeriods(range.start, range.group), [range.start, range.group]);
  const byType = useMemo(() => {
    const idx = {};
    for (const r of summary?.rows || []) idx[`${r.hazard}|${r.period}`] = r;
    return Object.fromEntries(HAZARD_ORDER.map((h) => [h, periods.map((p) =>
      idx[`${h}|${p}`] || { period: p, count: 0, orange: 0, red: 0 })]));
  }, [summary, periods]);

  const pickPeriod = (hazard) => (period) => {
    const end = new Date(`${period}T00:00:00Z`);
    if (range.group === "year") end.setUTCFullYear(end.getUTCFullYear() + 1);
    else end.setUTCMonth(end.getUTCMonth() + 1);
    onShowPeriod({ start: period, end: end.toISOString().slice(0, 10), hazard,
                   label: fmtPeriod(period, range.group) });
  };

  const cov = summary?.coverage;
  // Types GDACS began recording after the archive's first year look calm before that
  const late = Object.entries(cov?.recorded_since || {})
    .filter(([, y]) => y > startYear)
    .sort((a, b) => a[1] - b[1]);
  const coverageNote = late.length > 0 &&
    `Recorded from: ${late.map(([h, y]) => `${HAZARD_META[h].label.replace(" (GDACS)", "").toLowerCase()} ${y}`).join(", ")}. ` +
    "Lower bars before then reflect coverage, not calmer years.";

  return (
    <div style={S.page}>
      <div style={S.pageHead}>
        <div>
          <div className="eyebrow" style={{ color: "var(--accent)", marginBottom: 8 }}>Archive · since {startYear}</div>
          <h1 style={S.h1}>History</h1>
          <div style={S.cardSub}>
            Worldwide archive · USGS earthquakes M{status?.earthquake_min_magnitude ?? 5}+ and GDACS cyclones,
            floods, volcanoes, droughts and wildfires
            {cov?.first_event ? ` · ${fmtInt(cov.events)} events since ${cov.first_event.slice(0, 10)}` : ""}
          </div>
        </div>
        <button style={S.btn} onClick={load} disabled={loading}>{loading ? "Loading…" : "Refresh"}</button>
      </div>

      {status?.running && (
        <div style={H_S.progress}>
          <StatusBadge kind="warning" label="Loading the archive" />
          <span style={{ color: T.text2, fontSize: 12 }}>
            {status.current} · {status.percent ?? 0}% done. Totals grow as it loads.
          </span>
          <div style={H_S.progressTrack}><div style={{ ...H_S.progressFill, width: `${status.percent ?? 0}%` }} /></div>
        </div>
      )}
      {error && (
        <div style={S.errorBanner}>
          <StatusBadge kind="critical" label="Couldn't load history" />
          <span style={S.errorText}>{error}</span>
        </div>
      )}

      {/* Filters: one row above the charts */}
      <div style={H_S.filters}>
        <div role="group" aria-label="Time range" style={H_S.segmented}>
          {ranges.map((r) => (
            <button key={r.id} aria-pressed={r.id === rangeId} onClick={() => setRangeId(r.id)}
                    style={{ ...H_S.segBtn, ...(r.id === rangeId ? H_S.segBtnActive : {}) }}>
              {r.label}
            </button>
          ))}
        </div>
        <form onSubmit={(e) => { e.preventDefault(); setCountry(countryInput.trim()); }} style={{ display: "flex", gap: 6 }}>
          <input value={countryInput} onChange={(e) => setCountryInput(e.target.value)}
                 placeholder="Country, e.g. Pakistan" aria-label="Country" style={H_S.input} />
          <button type="submit" style={S.btn}>Apply</button>
          {country && (
            <button type="button" style={S.linkBtn} onClick={() => { setCountry(""); setCountryInput(""); }}>
              Clear
            </button>
          )}
        </form>
        <select value={minAlert} onChange={(e) => setMinAlert(e.target.value)} aria-label="Alert level"
                style={H_S.input}>
          <option value="">All alert levels</option>
          <option value="orange">Orange and Red</option>
          <option value="red">Red only</option>
        </select>
      </div>

      <h2 style={S.sectionTitle}>Is this normal? · last 30 days{country ? ` · ${country}` : ""}</h2>
      <div style={H_S.anomalies}>
        {anomalies.map((a) => <AnomalyCard key={a.hazard} a={a} />)}
      </div>

      <Card title={`Disasters per ${range.group}${country ? ` · ${country}` : ""}`}
            subtitle={<>
              Each panel has its own scale · click a bar to see those events on the map
              {coverageNote && <div style={{ marginTop: 2 }}>{coverageNote}</div>}
            </>}
            action={<button style={S.linkBtn} onClick={() => setAsTable((t) => !t)}>
              {asTable ? "Show charts" : "Show table"}</button>}
            style={{ marginBottom: 12 }}>
        {asTable ? (
          <div style={{ overflowX: "auto", maxHeight: 420 }}>
            <table style={S.table}>
              <thead>
                <tr>
                  <th style={S.th}>{range.group === "year" ? "Year" : "Month"}</th>
                  {HAZARD_ORDER.map((h) => <th key={h} style={{ ...S.th, ...S.num }}>{HAZARD_META[h].label.replace(" (GDACS)", "")}</th>)}
                </tr>
              </thead>
              <tbody>
                {periods.slice().reverse().map((p, ri) => (
                  <tr key={p}>
                    <td style={S.td}>{fmtPeriod(p, range.group)}</td>
                    {HAZARD_ORDER.map((h) => (
                      <td key={h} style={{ ...S.td, ...S.num }}>
                        {fmtInt(byType[h][periods.length - 1 - ri].count)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div style={H_S.multiples}>
            {HAZARD_ORDER.map((h) => (
              <PeriodBars key={h} hazard={h} series={byType[h]} group={range.group} onPick={pickPeriod(h)} />
            ))}
          </div>
        )}
      </Card>

      <Card title="Most severe events"
            subtitle={`${range.label}${country ? ` · ${country}` : ""} · by alert level, then severity · click a row to see it on the map`}>
        <TopEvents features={top} onFocus={onFocusEvent} />
      </Card>
    </div>
  );
}

const H_S = {
  filters: { display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center", marginBottom: 14 },
  segmented: { display: "flex", gap: 4 },
  segBtn: {
    background: "rgba(255,255,255,0.035)", color: T.text2, border: `1px solid ${T.border}`, padding: "7px 14px",
    fontSize: 12.5, cursor: "pointer", fontFamily: T.font, borderRadius: 999,
  },
  segBtnActive: { background: T.text, color: "#0f2747", borderColor: T.text },
  input: {
    background: "rgba(255,255,255,0.035)", color: T.text, border: `1px solid ${T.border}`, borderRadius: 999,
    padding: "7px 14px", fontSize: 12.5, fontFamily: T.font,
  },
  anomalies: {
    display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))", gap: 12, marginBottom: 12,
  },
  anomaly: { background: T.card, border: `1px solid ${T.border}`, borderRadius: 16, padding: "16px 18px", backdropFilter: "blur(14px)" },
  multiples: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))", gap: 16 },
  multiple: { minWidth: 0 },
  multipleHead: { display: "flex", justifyContent: "space-between", fontSize: 13, marginBottom: 2 },
  progress: {
    display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center", background: "rgba(251,179,21,0.08)",
    border: "1px solid rgba(251,179,21,0.30)", borderRadius: 8, padding: "10px 14px", marginBottom: 12,
  },
  progressTrack: { flexBasis: "100%", height: 4, background: "rgba(255,255,255,0.08)", borderRadius: 2 },
  progressFill: { height: 4, background: T.warning, borderRadius: 2 },
};

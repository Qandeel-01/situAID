import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { HAZARD_META, HAZARD_ORDER, HazardIcon, alertMeta } from "./hazards.jsx";
import { fmtPeople } from "./impact.jsx";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";
const REFRESH_MS = 60 * 1000;

// ── Tokens (dark theme, matches App.jsx) ──────────────────────────────────────
// Series colour validated with the dataviz palette checker on the card surface.
const T = {
  page: "#0f2747",
  card: "rgba(23,55,95,0.86)",
  border: "rgba(155,175,208,0.18)",
  text: "#f5f7fb",
  text2: "#cdd5db",
  grid: "#2a4a73",
  baseline: "#6b84a6",
  fire: "#e76624",
  good: "#0aac23",
  warning: "#fbb315",
  critical: "#dc3c3d",
  font: "var(--font)",
  display: "var(--display)",
};

// ── Formatting ────────────────────────────────────────────────────────────────

const fmtInt = (n) => (n == null ? "—" : Number(n).toLocaleString());
const fmtMW = (n) => (n == null ? "—" : `${Math.round(n).toLocaleString()} MW`);
function fmtCoord(lat, lon) {
  if (lat == null || lon == null) return "—";
  return `${Math.abs(lat).toFixed(3)}°${lat >= 0 ? "N" : "S"}, ${Math.abs(lon).toFixed(3)}°${lon >= 0 ? "E" : "W"}`;
}
function fmtAgo(iso) {
  if (!iso) return "—";
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  const h = Math.round(mins / 60);
  if (h < 48) return `${h} h ago`;
  return `${Math.round(h / 24)} d ago`;
}
const fmtDay = (isoDate) =>
  new Date(`${isoDate}T00:00:00Z`).toLocaleDateString(undefined, {
    weekday: "short", day: "numeric", timeZone: "UTC",
  });
const fmtDayLong = (isoDate) =>
  new Date(`${isoDate}T00:00:00Z`).toLocaleDateString(undefined, {
    weekday: "long", month: "short", day: "numeric", timeZone: "UTC",
  });

// ── Data ──────────────────────────────────────────────────────────────────────

async function getJson(path) {
  const res = await fetch(`${API}${path}`);
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
  return res.json();
}

function useDashboardData() {
  const [data, setData] = useState({ stats: null, incidents: [], alerts: [], health: null, hazards: [], ranking: [] });
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [updated, setUpdated] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [stats, inc, al, health, hz, rk] = await Promise.all([
        getJson("/stats?days=7"),
        getJson("/incidents?hours=48&limit=10"),
        getJson("/alerts?limit=6"),
        getJson("/health"),
        getJson("/hazards?days=7&include_fires=false"),
        getJson("/impact/ranking?days=7&limit=8").catch(() => ({ events: [] })),
      ]);
      setData({ stats, incidents: inc.features || [], alerts: al.alerts || [], health,
                hazards: hz.features || [], ranking: rk.events || [] });
      setError(null);
      setUpdated(new Date());
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const id = setInterval(load, REFRESH_MS);
    return () => clearInterval(id);
  }, [load]);

  return { ...data, error, loading, updated, reload: load };
}

// ── Building blocks ───────────────────────────────────────────────────────────

function Card({ title, subtitle, action, children, style }) {
  return (
    <section style={{ ...S.card, ...style }}>
      {(title || action) && (
        <header style={S.cardHead}>
          <div>
            <h2 style={S.cardTitle}>{title}</h2>
            {subtitle && <div style={S.cardSub}>{subtitle}</div>}
          </div>
          {action}
        </header>
      )}
      {children}
    </section>
  );
}

function StatTile({ label, value, detail }) {
  return (
    <div style={S.tile}>
      <div style={S.tileLabel}>{label}</div>
      <div style={S.tileValue}>{value}</div>
      {detail && <div style={S.tileDetail}>{detail}</div>}
    </div>
  );
}

function niceMax(v) {
  if (v <= 0) return 4;
  const mag = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * mag >= v) return m * mag;
  return 10 * mag;
}

function useWidth() {
  const ref = useRef(null);
  const [w, setW] = useState(0);
  useLayoutEffect(() => {
    if (!ref.current) return;
    const ro = new ResizeObserver(([e]) => setW(e.contentRect.width));
    ro.observe(ref.current);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

/** Single-series bar chart: rounded data-end, hover tooltip, table view. */
function DailyBars({ data, valueKey, unit, color }) {
  const [ref, width] = useWidth();
  const [hover, setHover] = useState(null);
  const [asTable, setAsTable] = useState(false);

  const H = 190, M = { top: 12, right: 8, bottom: 26, left: 44 };
  const innerW = Math.max(0, width - M.left - M.right);
  const innerH = H - M.top - M.bottom;
  const max = niceMax(Math.max(0, ...data.map((d) => d[valueKey])));
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => f * max);
  const band = data.length ? innerW / data.length : 0;
  const barW = Math.max(2, Math.min(36, band - 8));
  const y = (v) => innerH - (v / max) * innerH;

  // Bar with a 4px rounded top, square at the baseline
  function barPath(x, top, w) {
    const h = innerH - top;
    if (h <= 0) return "";
    const r = Math.min(4, w / 2, h);
    return `M${x},${innerH} V${top + r} Q${x},${top} ${x + r},${top} H${x + w - r} Q${x + w},${top} ${x + w},${top + r} V${innerH} Z`;
  }

  const toggle = (
    <button style={S.linkBtn} onClick={() => setAsTable((t) => !t)}>
      {asTable ? "Show chart" : "Show table"}
    </button>
  );

  if (asTable) {
    return (
      <div>
        <div style={S.chartTools}>{toggle}</div>
        <table style={S.table}>
          <thead>
            <tr><th style={S.th}>Day (UTC)</th><th style={{ ...S.th, ...S.num }}>{unit}</th></tr>
          </thead>
          <tbody>
            {data.map((d) => (
              <tr key={d.date}>
                <td style={S.td}>{fmtDayLong(d.date)}</td>
                <td style={{ ...S.td, ...S.num }}>{fmtInt(d[valueKey])}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <div>
      <div style={S.chartTools}>{toggle}</div>
      <div ref={ref} style={{ position: "relative", width: "100%" }}>
        {width > 0 && (
          <svg width={width} height={H} role="img"
               aria-label={`${unit} per day, last ${data.length} days`}>
            <g transform={`translate(${M.left},${M.top})`}>
              {ticks.map((t) => (
                <g key={t}>
                  <line x1={0} x2={innerW} y1={y(t)} y2={y(t)}
                        stroke={t === 0 ? T.baseline : T.grid} strokeWidth={1} />
                  <text x={-8} y={y(t)} dy="0.32em" textAnchor="end" style={S.axisText}>
                    {fmtInt(t)}
                  </text>
                </g>
              ))}
              {data.map((d, i) => {
                const x = i * band + (band - barW) / 2;
                const v = d[valueKey];
                const dim = hover != null && hover !== i;
                return (
                  <g key={d.date}>
                    <path d={barPath(x, y(v), barW)} fill={color} opacity={dim ? 0.45 : 1} />
                    <text x={i * band + band / 2} y={innerH + 17} textAnchor="middle" style={S.axisText}>
                      {fmtDay(d.date)}
                    </text>
                    {/* Hit target: the whole column, larger than the bar */}
                    <rect x={i * band} y={0} width={band} height={innerH} fill="transparent"
                          onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)} />
                  </g>
                );
              })}
            </g>
          </svg>
        )}
        {hover != null && data[hover] && (
          <div style={{
            ...S.tooltip,
            left: Math.min(Math.max(M.left + hover * band + band / 2, 70), width - 70),
            top: M.top + y(data[hover][valueKey]) - 8,
          }}>
            <div style={S.tooltipTitle}>{fmtDayLong(data[hover].date)}</div>
            <div><span style={{ ...S.swatch, background: color }} />
              {fmtInt(data[hover][valueKey])} {unit.toLowerCase()}</div>
          </div>
        )}
      </div>
    </div>
  );
}

function StatusBadge({ kind, label }) {
  const map = {
    good: { color: T.good, icon: "●" },
    warning: { color: T.warning, icon: "▲" },
    critical: { color: T.critical, icon: "✕" },
  };
  const m = map[kind];
  return (
    <span style={S.badge}>
      <span style={{ color: m.color }} aria-hidden="true">{m.icon}</span> {label}
    </span>
  );
}

function PipelineStatus({ health }) {
  if (!health) return <div style={S.muted}>No status yet.</div>;
  const ing = health.ingest || {};
  let kind = "good", label = "Healthy";
  if (ing.running) { kind = "warning"; label = "Ingest running"; }
  else if (ing.last_error) { kind = "critical"; label = "Last run had an error"; }
  else if (!ing.last_finished) { kind = "warning"; label = "Waiting for first run"; }

  const rows = [
    ["Last ingest", ing.last_finished ? fmtAgo(ing.last_finished) : "—"],
    ["New detections", fmtInt(ing.last_inserted)],
    ["Next run", ing.next_run ? new Date(ing.next_run).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "—"],
    ["Disaster feeds", (() => {
      const hz = health.hazard_feeds || {};
      if (hz.running) return "Updating…";
      if (hz.last_error) return "Last update failed";
      return hz.last_finished ? `USGS + GDACS · ${fmtAgo(hz.last_finished)}` : "Waiting for first run";
    })()],
    ["Flood mapping", health.gee ? "Earth Engine connected" : "Earth Engine not configured"],
    ["Chat AI", !health.llm?.configured
      ? "Not configured"
      : health.llm.provider === "gemini" ? `Gemini · ${health.llm.model}` : `Claude · ${health.llm.model}`],
  ];
  return (
    <div>
      <StatusBadge kind={kind} label={label} />
      {ing.last_error && <div style={S.errorText}>{ing.last_error}</div>}
      <dl style={S.dl}>
        {rows.map(([k, v]) => (
          <div key={k} style={S.dlRow}><dt style={S.dt}>{k}</dt><dd style={S.dd}>{v}</dd></div>
        ))}
      </dl>
    </div>
  );
}

function TopFires({ incidents, onFocusFire }) {
  const rows = [...incidents]
    .sort((a, b) => (b.properties.max_frp || 0) - (a.properties.max_frp || 0))
    .slice(0, 10);
  if (!rows.length) return <div style={S.muted}>No fires detected in the last 48 hours.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table style={S.table}>
        <thead>
          <tr>
            <th style={S.th}>Location</th>
            <th style={{ ...S.th, ...S.num }}>Max FRP</th>
            <th style={{ ...S.th, ...S.num }}>Detections</th>
            <th style={S.th}>Last seen</th>
            <th style={S.th}>Alert</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((f) => {
            const p = f.properties;
            return (
              <tr key={p.incident_id} style={S.clickRow} tabIndex={0}
                  title="Show on map"
                  onClick={() => onFocusFire(p)}
                  onKeyDown={(e) => e.key === "Enter" && onFocusFire(p)}>
                <td style={S.td}>{fmtCoord(p.lat, p.lon)}</td>
                <td style={{ ...S.td, ...S.num }}>{fmtMW(p.max_frp)}</td>
                <td style={{ ...S.td, ...S.num }}>{fmtInt(p.pixel_count)}</td>
                <td style={S.td}>{fmtAgo(p.last_seen)}</td>
                <td style={S.td}>{p.alerted ? "Sent" : "—"}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function HazardTiles({ byType }) {
  return (
    <div style={S.hazardTiles}>
      {HAZARD_ORDER.map((h) => {
        const c = byType?.[h] || { total: 0, orange: 0, red: 0 };
        const total = h === "wildfire" ? (c.firms_active_24h ?? 0) : c.total;
        return (
          <div key={h} style={S.hazardTile}>
            <div style={S.tileLabel}>
              <HazardIcon hazard={h} size={14} style={{ verticalAlign: -2, marginRight: 4 }} />{h === "wildfire" ? "Active fires" : HAZARD_META[h].label}
            </div>
            <div style={S.tileValue}>{fmtInt(total)}</div>
            <div style={S.tileDetail}>
              {h === "wildfire" ? `satellite, 24 h · GDACS: ${c.total}` : (
                <>
                  <span style={{ color: alertMeta("red").color }} aria-hidden="true">●</span> {c.red} red{" "}
                  <span style={{ color: alertMeta("orange").color, marginLeft: 6 }} aria-hidden="true">●</span> {c.orange} orange
                </>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

const ALERT_RANK = { red: 3, orange: 2, green: 1 };
const TYPE_RANK = Object.fromEntries(HAZARD_ORDER.map((h, i) => [h, i]));

/**
 * "Major" = Orange/Red alerts, earthquakes of M6+, and every current cyclone, flood,
 * volcano and drought (GDACS lists only significant ones). Small green quakes and
 * GDACS wildfires (covered by the satellite section) are left out.
 */
function majorHazards(hazards) {
  return hazards
    .filter(({ properties: p }) =>
      p.alert_level === "red" || p.alert_level === "orange" ||
      (p.hazard === "earthquake" ? (p.magnitude ?? p.severity ?? 0) >= 6 : p.hazard !== "wildfire"))
    .sort((a, b) =>
      (ALERT_RANK[b.properties.alert_level] || 0) - (ALERT_RANK[a.properties.alert_level] || 0) ||
      TYPE_RANK[a.properties.hazard] - TYPE_RANK[b.properties.hazard] ||
      new Date(b.properties.started_at) - new Date(a.properties.started_at));
}

/**
 * Ranked bars, one series (people in the zone). Broad GDACS alert areas are ranked
 * after precise zones and marked "upper bound", since they overstate who is affected.
 */
function ImpactRanking({ rows, onFocus }) {
  if (!rows.length) {
    return <div style={S.muted}>Impact is being calculated for current disasters; check back in a few minutes.</div>;
  }
  const max = Math.max(...rows.filter((r) => !r.broad_area).map((r) => r.people_total || 0), 1);
  return (
    <div role="list" style={{ display: "grid", gap: 6 }}>
      {rows.map((r) => {
        const w = Math.min(100, ((r.people_total || 0) / max) * 100);
        const a = alertMeta(r.alert_level);
        const tip = `${r.title}: ${(r.people_total || 0).toLocaleString()} people in ${r.zone_label?.toLowerCase()}` +
          (r.broad_area ? " (broad alert area, upper bound)" : "");
        return (
          <div key={r.id} role="listitem" tabIndex={0} title={tip} style={{ ...S.clickRow, display: "grid",
               gridTemplateColumns: "minmax(180px, 2fr) 3fr 90px", gap: 12, alignItems: "center", padding: "4px 2px" }}
               onClick={() => onFocus({ lat: r.lat, lon: r.lon })}
               onKeyDown={(e) => e.key === "Enter" && onFocus({ lat: r.lat, lon: r.lon })}>
            <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
              <HazardIcon hazard={r.hazard} size={14} style={{ color: a.color, flexShrink: 0 }} />
              <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{r.title}</span>
            </div>
            <div style={{ height: 10, background: "rgba(155,175,208,0.10)", borderRadius: 4 }}>
              <div style={{ width: `${r.broad_area ? 100 : w}%`, height: "100%", borderRadius: 4,
                            background: r.broad_area
                              ? "repeating-linear-gradient(45deg, #338ced 0 4px, rgba(51,140,237,0.35) 4px 8px)"
                              : "#338ced" }} />
            </div>
            <div style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", fontWeight: 600 }}>
              {fmtPeople(r.people_total)}
              {r.broad_area && <div style={{ fontSize: 10.5, fontWeight: 400, color: T.text2 }}>upper bound</div>}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function MajorHazards({ hazards, onFocus }) {
  const rows = majorHazards(hazards).slice(0, 12);
  if (!rows.length) return <div style={S.muted}>No current disasters in the feeds.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table style={S.table}>
        <thead>
          <tr>
            <th style={S.th}>Event</th>
            <th style={S.th}>Alert</th>
            <th style={S.th}>Severity</th>
            <th style={S.th}>Where</th>
            <th style={{ ...S.th, textAlign: "right" }} title="People living in the impact zone (WorldPop 2020)">People in zone</th>
            <th style={S.th}>Started</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((f) => {
            const p = f.properties;
            const [lon, lat] = f.geometry.coordinates;
            const a = alertMeta(p.alert_level);
            return (
              <tr key={p.id} style={S.clickRow} tabIndex={0} title="Show on map"
                  onClick={() => onFocus({ lat, lon })}
                  onKeyDown={(e) => e.key === "Enter" && onFocus({ lat, lon })}>
                <td style={{ ...S.td, whiteSpace: "normal", minWidth: 200 }}>
                  <HazardIcon hazard={p.hazard} size={14} style={{ verticalAlign: -2, marginRight: 6, color: alertMeta(p.alert_level).color }} />{p.title}
                  {p.tsunami ? " · tsunami flag" : ""}
                </td>
                <td style={S.td}><span style={{ color: a.color }} aria-hidden="true">●</span> {p.alert_level || "—"}</td>
                <td style={{ ...S.td, whiteSpace: "normal" }}>{p.severity_text || "—"}</td>
                <td style={{ ...S.td, whiteSpace: "normal" }}>{p.place || p.country || "—"}</td>
                <td style={{ ...S.td, textAlign: "right", fontVariantNumeric: "tabular-nums" }}
                    title={p.people_upper_bound ? "Broad alert area: an upper bound, not the people actually affected" : undefined}>
                  {p.people_affected == null ? "…" : (p.people_upper_bound ? "≤ " : "") + fmtPeople(p.people_affected)}
                </td>
                <td style={S.td}>{fmtAgo(p.started_at)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function RecentAlerts({ alerts }) {
  if (!alerts.length) return <div style={S.muted}>No alerts sent yet.</div>;
  return (
    <ul style={S.alertList}>
      {alerts.map((a) => (
        <li key={a.id} style={S.alertItem}>
          <div style={S.alertMeta}>
            <HazardIcon hazard={a.hazard === "fire" ? "wildfire" : a.hazard} size={13} style={{ verticalAlign: -2, marginRight: 4 }} />
            {a.hazard ? a.hazard[0].toUpperCase() + a.hazard.slice(1) : "Alert"} · {fmtAgo(a.sent_at)}
          </div>
          <div style={S.alertText}>{a.message}</div>
        </li>
      ))}
    </ul>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

export default function Dashboard({ onFocusFire }) {
  const { stats, incidents, alerts, health, hazards, ranking, error, loading, updated, reload } = useDashboardData();
  const k = stats?.kpis || {};
  const top = stats?.strongest_fire;
  const daily = stats?.daily || [];

  return (
    <div style={S.page}>
      <div style={S.pageHead}>
        <div>
          <div className="eyebrow" style={{ color: "var(--accent)", marginBottom: 8 }}>Dashboard</div>
          <h1 style={S.h1}>Overview</h1>
          <div style={S.cardSub}>
            {updated ? `Updated ${updated.toLocaleTimeString()}` : "Loading…"} · refreshes every minute
          </div>
        </div>
        <button style={S.btn} onClick={reload} disabled={loading}>
          {loading ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      {error && (
        <div style={S.errorBanner}>
          <StatusBadge kind="critical" label="Couldn't load dashboard data" />
          <span style={S.errorText}>{error}</span>
        </div>
      )}

      <h2 style={S.sectionTitle}>Disasters now</h2>
      <HazardTiles byType={stats?.hazards_7d} />

      <Card title="Major disasters" style={{ marginBottom: 12 }}
            subtitle="Orange/Red alerts, M6+ earthquakes and current cyclones, floods, volcanoes and droughts (USGS, GDACS) · click a row to view it on the map">
        <MajorHazards hazards={hazards} onFocus={onFocusFire} />
      </Card>

      <Card title="Most people affected" style={{ marginBottom: 12 }}
            subtitle="Current disasters by people living in their impact zone (WorldPop 2020) · click a row to view it on the map">
        <ImpactRanking rows={ranking} onFocus={onFocusFire} />
      </Card>

      <h2 style={S.sectionTitle}>Wildfires (satellite)</h2>
      <div style={S.tiles}>
        <StatTile label="Active fires" value={fmtInt(k.active_fires_24h)} detail="burning in the last 24 h" />
        <StatTile label="New fires" value={fmtInt(k.new_fires_24h)} detail="first seen in the last 24 h" />
        <StatTile label="Satellite detections" value={fmtInt(k.detections_24h)} detail="last 24 h" />
        <StatTile
          label="Strongest fire"
          value={top ? fmtMW(top.max_frp) : "—"}
          detail={top ? fmtCoord(top.lat, top.lon) : "none in the last 24 h"}
        />
        <StatTile label="Alerts sent" value={fmtInt(k.alerts_24h)} detail="last 24 h" />
      </div>

      <div style={S.charts}>
        <Card title="Satellite fire detections" subtitle="Per day, last 7 days (UTC)">
          <DailyBars data={daily} valueKey="detections" unit="Detections" color={T.fire} />
        </Card>
        <Card title="New fires" subtitle="Fires first seen per day, last 7 days (UTC)">
          <DailyBars data={daily} valueKey="new_fires" unit="New fires" color={T.fire} />
        </Card>
      </div>

      <div style={S.lower}>
        <Card title="Largest fires" subtitle="Last 48 hours, by fire radiative power · click a row to view it on the map"
              style={{ minWidth: 0 }}>
          <TopFires incidents={incidents} onFocusFire={onFocusFire} />
        </Card>
        <div style={S.sideCol}>
          <Card title="Pipeline status"><PipelineStatus health={health} /></Card>
          <Card title="Recent alerts"><RecentAlerts alerts={alerts} /></Card>
        </div>
      </div>
    </div>
  );
}

// ── Styles ────────────────────────────────────────────────────────────────────

const S = {
  page: {
    position: "absolute", inset: 0, overflowY: "auto",
    background: "radial-gradient(1100px 520px at 85% -8%, rgba(227,195,157,0.10), transparent 60%), radial-gradient(900px 500px at -10% 110%, rgba(155,175,208,0.12), transparent 60%), #0f2747",
    color: T.text, fontFamily: T.font, padding: "30px 34px 44px", boxSizing: "border-box", zIndex: 40,
  },
  pageHead: { display: "flex", alignItems: "flex-end", justifyContent: "space-between", marginBottom: 24 },
  h1: { margin: 0, fontSize: 34, fontWeight: 600, fontFamily: T.display, letterSpacing: "-0.02em" },
  btn: {
    background: "rgba(255,255,255,0.04)", color: T.text, border: `1px solid ${T.border}`,
    borderRadius: 999, padding: "7px 16px", fontSize: 12.5, cursor: "pointer", fontFamily: T.font,
  },
  linkBtn: {
    background: "none", border: "none", color: T.text2, fontSize: 12, cursor: "pointer",
    padding: 0, textDecoration: "underline", textUnderlineOffset: 3, fontFamily: T.font,
  },
  tiles: {
    display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 12, marginBottom: 12,
  },
  sectionTitle: { fontSize: 10.5, fontWeight: 600, color: "#66726f", margin: "18px 0 10px",
                  textTransform: "uppercase", letterSpacing: "0.12em" },
  hazardTiles: {
    display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))", gap: 12, marginBottom: 12,
  },
  hazardTile: { background: T.card, border: `1px solid ${T.border}`, borderRadius: 16, padding: "16px 18px", backdropFilter: "blur(14px)" },
  tile: { background: T.card, border: `1px solid ${T.border}`, borderRadius: 16, padding: "16px 18px", backdropFilter: "blur(14px)" },
  tileLabel: { fontSize: 12, color: T.text2, marginBottom: 10 },
  tileValue: { fontSize: 36, fontWeight: 600, lineHeight: 1, fontFamily: T.display, letterSpacing: "-0.02em", fontVariantNumeric: "tabular-nums" },
  tileDetail: { fontSize: 12, color: T.text2, marginTop: 4 },
  charts: {
    display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(340px, 1fr))", gap: 12, marginBottom: 12,
  },
  lower: {
    display: "grid", gridTemplateColumns: "minmax(0, 2fr) minmax(260px, 1fr)", gap: 12, alignItems: "start",
  },
  sideCol: { display: "flex", flexDirection: "column", gap: 12, minWidth: 0 },
  card: { background: T.card, border: `1px solid ${T.border}`, borderRadius: 16, padding: 18, backdropFilter: "blur(14px)" },
  cardHead: { display: "flex", justifyContent: "space-between", alignItems: "flex-start", marginBottom: 8 },
  cardTitle: { margin: 0, fontSize: 15, fontWeight: 600, fontFamily: T.display },
  cardSub: { fontSize: 12, color: T.text2, marginTop: 2 },
  chartTools: { display: "flex", justifyContent: "flex-end", marginBottom: 4 },
  axisText: { fill: T.text2, fontSize: 11, fontVariantNumeric: "tabular-nums", fontFamily: T.font },
  tooltip: {
    position: "absolute", transform: "translate(-50%, -100%)", pointerEvents: "none",
    background: "#17375f", border: "1px solid rgba(255,255,255,0.14)", borderRadius: 10,
    padding: "6px 10px", fontSize: 12, whiteSpace: "nowrap", color: T.text,
    boxShadow: "0 4px 14px rgba(0,0,0,0.4)",
  },
  tooltipTitle: { color: T.text2, marginBottom: 2 },
  swatch: { display: "inline-block", width: 8, height: 8, borderRadius: 2, marginRight: 6 },
  table: { width: "100%", borderCollapse: "collapse", fontSize: 13 },
  th: {
    textAlign: "left", fontWeight: 500, color: T.text2, fontSize: 12,
    padding: "6px 8px", borderBottom: `1px solid ${T.border}`,
  },
  td: { padding: "8px", borderBottom: `1px solid ${T.border}`, whiteSpace: "nowrap" },
  num: { textAlign: "right", fontVariantNumeric: "tabular-nums" },
  clickRow: { cursor: "pointer" },
  badge: { fontSize: 13, fontWeight: 500 },
  dl: { margin: "10px 0 0" },
  dlRow: { display: "flex", justifyContent: "space-between", padding: "5px 0", borderBottom: `1px solid ${T.border}`, fontSize: 13 },
  dt: { color: T.text2 },
  dd: { margin: 0, textAlign: "right" },
  muted: { color: T.text2, fontSize: 13, padding: "8px 0" },
  errorBanner: {
    display: "flex", gap: 12, alignItems: "center", background: "rgba(220,60,61,0.10)",
    border: "1px solid rgba(220,60,61,0.35)", borderRadius: 8, padding: "10px 14px", marginBottom: 12,
  },
  errorText: { color: T.text2, fontSize: 12, marginTop: 4, wordBreak: "break-word" },
  alertList: { listStyle: "none", margin: 0, padding: 0 },
  alertItem: { padding: "8px 0", borderBottom: `1px solid ${T.border}` },
  alertMeta: { fontSize: 12, color: T.text2, marginBottom: 2 },
  alertText: { fontSize: 13, lineHeight: 1.4 },
};

// Shared with the History page
export { Card, StatTile, StatusBadge, S as styles, T as tokens, fmtInt, fmtAgo, getJson, niceMax, useWidth };

import React from "react";

// 24×24 line icons, drawn for this app. Paths are also used on canvas (Path2D) for map symbols.
export const ICON_PATHS = {
  earthquake: "M2 12h4l2-5 3 11 3-14 2.5 9 1.5-1h4",
  cyclone: "M12 12m-2.2 0a2.2 2.2 0 1 0 4.4 0a2.2 2.2 0 1 0 -4.4 0M5 9.5C6.4 5.6 10 4 14.5 4.6M19 14.5C17.6 18.4 14 20 9.5 19.4M4.6 14.5C3.9 11 5.3 8.6 8 7.4M19.4 9.5C20.1 13 18.7 15.4 16 16.6",
  flood: "M3 9c1.5 0 1.5-1.2 3-1.2S7.5 9 9 9s1.5-1.2 3-1.2S13.5 9 15 9s1.5-1.2 3-1.2S19.5 9 21 9M3 14c1.5 0 1.5-1.2 3-1.2s1.5 1.2 3 1.2 1.5-1.2 3-1.2 1.5 1.2 3 1.2 1.5-1.2 3-1.2 1.5 1.2 3 1.2M3 19c1.5 0 1.5-1.2 3-1.2s1.5 1.2 3 1.2 1.5-1.2 3-1.2 1.5 1.2 3 1.2 1.5-1.2 3-1.2 1.5 1.2 3 1.2",
  volcano: "M3 20l5.5-9h2l1.5 2 1.5-2h2L21 20zM10.5 8.5C10 6.5 11 5 12.5 5c.6-1.5 2.8-1.8 3.8-.4M12 3.2c.3-.8 1-1.2 1.8-1.2",
  drought: "M12 7.5a4.5 4.5 0 1 0 0 9a4.5 4.5 0 1 0 0-9M12 2v2.2M12 19.8V22M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2 12h2.2M19.8 12H22M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6",
  wildfire: "M12 21c-3.9 0-6.5-2.6-6.5-6.1 0-3.2 2.4-5.1 3.6-7.6.6 1.5 1.4 2.4 2.4 2.9C11.6 7 12.7 4.6 14.6 3c-.2 2.9 1.5 4.6 2.9 6.6 1 1.4 1.5 3 1.5 5.1 0 3.6-2.9 6.3-7 6.3zM12 21c-1.7 0-2.8-1.1-2.8-2.7 0-1.8 1.6-2.7 2.3-4.3.9 1.2 3.3 2.2 3.3 4.4 0 1.5-1.2 2.6-2.8 2.6z",
  // Navigation
  live: "M12 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 19a10 10 0 0 1 0-14M19 5a10 10 0 0 1 0 14",
  simulate: "M12 3l8.5 4.9v8.2L12 21l-8.5-4.9V7.9zM12 12l8.5-4.9M12 12v9M12 12L3.5 7.1",
  dashboard: "M4 4h7v9H4zM13 4h7v5h-7zM13 11h7v9h-7zM4 15h7v5H4z",
  history: "M3.5 12a8.5 8.5 0 1 0 2.6-6.1M3 4v4.5h4.5M12 7.5V12l3 2",
  layers: "M12 3l9 5-9 5-9-5zM3 13l9 5 9-5M3 17.5l9 5 9-5",
  play: "M8 5.5v13l10.5-6.5z",
  pause: "M7.5 5h3v14h-3zM13.5 5h3v14h-3z",
  replay: "M4 12a8 8 0 1 0 2.4-5.7M4 4v4.5h4.5",
  close: "M6 6l12 12M18 6L6 18",
  chat: "M4 5h16v11H9l-5 4z",
  bell: "M6 16V11a6 6 0 1 1 12 0v5l1.5 2h-15zM10 20.5a2.2 2.2 0 0 0 4 0",
  target: "M12 12m-7 0a7 7 0 1 0 14 0a7 7 0 1 0 -14 0M12 2v4M12 18v4M2 12h4M18 12h4",
  cube: "M12 3l8.5 4.9v8.2L12 21l-8.5-4.9V7.9z",
  globe: "M12 12m-9 0a9 9 0 1 0 18 0a9 9 0 1 0 -18 0M3 12h18M12 3c2.5 2.6 3.7 5.6 3.7 9s-1.2 6.4-3.7 9c-2.5-2.6-3.7-5.6-3.7-9S9.5 5.6 12 3",
  mountain: "M2 20l7-12 4 6 2.5-3.5L22 20z",
  satellite: "M13 7l4 4-6 6-4-4zM6 14l-3 3 4 4 3-3M14 6l3-3 4 4-3 3M16 16.5a3.5 3.5 0 0 0 0-5",
  send: "M4 12l16-8-6 16-2.5-6.5z",
  arrow: "M5 12h14M13 6l6 6-6 6",
  // Impact: people and facility types
  people: "M9 8m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0M3.5 20c0-3.3 2.5-5.5 5.5-5.5s5.5 2.2 5.5 5.5M16 5.5a2.6 2.6 0 0 1 0 5M17.5 14.6c1.9.6 3 2.6 3 5.4",
  health: "M9.5 3.5h5v6h6v5h-6v6h-5v-6h-6v-5h6z",
  education: "M2 9.5l10-5 10 5-10 5zM6 11.5v4.5c1.6 1.6 3.8 2.5 6 2.5s4.4-.9 6-2.5v-4.5M21.5 9.5v5.5",
  emergency: "M12 3l7.5 3v5.5c0 4.6-3.2 8.2-7.5 9.5-4.3-1.3-7.5-4.9-7.5-9.5V6z",
  power: "M13 2.5L5 13.5h6.5L10.5 21.5l8.5-11h-6.5z",
  water: "M12 3.5c3.4 4.2 5.8 7.6 5.8 10.6a5.8 5.8 0 0 1-11.6 0c0-3 2.4-6.4 5.8-10.6z",
  tsunami: "M2 18c1.7 0 2.3-1.4 4-1.4s2.3 1.4 4 1.4 2.3-1.4 4-1.4 2.3 1.4 4 1.4 2.3-1.4 4-1.4M3 13.5C4.2 8.2 8.6 5 13.6 5.6c-2.6 1.1-3.7 3.9-2.2 6 1.3 1.8 3.8 1.8 5.1.6",
  airports: "M21 15.5l-7.5-4V5a1.5 1.5 0 0 0-3 0v6.5L3 15.5v2l7.5-2.2v4l-2 1.5v1.5l3.5-1 3.5 1v-1.5l-2-1.5v-4l7.5 2.2z",
};

export function Icon({ name, size = 18, stroke = 1.6, style, title, fill = false }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill={fill ? "currentColor" : "none"}
         stroke={fill ? "none" : "currentColor"} strokeWidth={stroke} strokeLinecap="round"
         strokeLinejoin="round" style={{ flexShrink: 0, ...style }} aria-hidden={title ? undefined : true}
         role={title ? "img" : undefined}>
      {title && <title>{title}</title>}
      <path d={ICON_PATHS[name]} />
    </svg>
  );
}

/** Logo mark: concentric rings, the "situation" radiating from a point. */
export function Logo({ size = 28 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <defs>
        <radialGradient id="lg" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="#e3c39d" />
          <stop offset="100%" stopColor="#e3c39d" stopOpacity="0" />
        </radialGradient>
      </defs>
      <circle cx="16" cy="16" r="15" fill="url(#lg)" opacity="0.18" />
      <circle cx="16" cy="16" r="10.5" fill="none" stroke="#e3c39d" strokeOpacity="0.45" strokeWidth="1.2" />
      <circle cx="16" cy="16" r="6" fill="none" stroke="#e3c39d" strokeOpacity="0.8" strokeWidth="1.4" />
      <circle cx="16" cy="16" r="2.4" fill="#e3c39d" />
    </svg>
  );
}

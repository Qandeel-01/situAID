// Decoding and colouring of simulation grids (row 0 = north, column 0 = west).

export function decodeGrid(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Float32Array(bytes.buffer);
}

const lerp = (a, b, t) => a + (b - a) * t;
function ramp(stops, t) {
  t = Math.min(1, Math.max(0, t));
  for (let i = 1; i < stops.length; i++) {
    if (t <= stops[i][0]) {
      const [t0, c0] = stops[i - 1], [t1, c1] = stops[i];
      const k = (t - t0) / (t1 - t0 || 1);
      return [lerp(c0[0], c1[0], k), lerp(c0[1], c1[1], k), lerp(c0[2], c1[2], k)];
    }
  }
  return stops[stops.length - 1][1];
}
const hex = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];

// Terrain: deep teal lowlands → mint → sand → rust peaks (the relief-print look)
// Steel blue lowlands → mist → sand → umber peaks (the app palette)
const TERRAIN = [[0, hex("#2c4566")], [0.25, hex("#4b6382")], [0.5, hex("#a4b5c4")],
                 [0.72, hex("#cdd5db")], [0.86, hex("#e3c39d")], [1, hex("#a68868")]];
// Earthquake: the USGS ShakeMap intensity colours (MMI I–X), the field's own convention
const MMI = [[1, "#ffffff"], [2, "#bfccff"], [3, "#a0e6ff"], [4, "#80ffff"], [5, "#7aff93"],
             [6, "#ffff00"], [7, "#ffc800"], [8, "#ff9100"], [9, "#ff0000"], [10, "#c80000"]].map(([v, h]) => [v, hex(h)]);
export const MMI_LABELS = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"];
export const MMI_WORDS = ["", "Not felt", "Weak", "Weak", "Light", "Moderate", "Strong", "Very strong",
                          "Severe", "Violent", "Extreme"];
export function mmiColor(v) {
  return ramp(MMI.map(([m, c]) => [(m - 1) / 9, c]), (v - 1) / 9);
}
export const mmiCss = (v) => `rgb(${mmiColor(v).map(Math.round).join(",")})`;

// Fire: by time since the fire arrived — white-hot front, orange, then dark embers
const FIRE = [[0, hex("#fff3c4")], [0.08, hex("#ffc45e")], [0.25, hex("#ff7a1f")],
              [0.6, hex("#b8300a")], [1, hex("#3d1207")]];
// Water: shallow cyan → deep blue
const WATER = [[0, hex("#a6ecff")], [0.35, hex("#4cb8ff")], [1, hex("#1440b8")]];

// Cyclone wind: the Saffir-Simpson colours used on hurricane track maps (km/h, 1-min sustained)
export const WIND_CLASSES = [
  [0, "#5ebaff", "TD", "Depression"], [63, "#00faf4", "TS", "Tropical storm"], [119, "#ffffcc", "1", "Category 1"],
  [154, "#ffe775", "2", "Category 2"], [178, "#ffc140", "3", "Category 3"], [209, "#ff8f20", "4", "Category 4"],
  [252, "#ff6060", "5", "Category 5"]];
export function windClass(kmh) {
  let c = WIND_CLASSES[0];
  for (const w of WIND_CLASSES) if (kmh >= w[0]) c = w;
  return c;
}
export const windColor = (kmh) => hex(windClass(kmh)[1]);
// Tsunami: white wavefront → cyan → deep blue as the wave passes
const WAVE = [[0, hex("#ffffff")], [0.12, hex("#a6ecff")], [0.45, hex("#3d9bff")], [1, hex("#163d8f")]];
export function waveColor(ageFrac) { return ramp(WAVE, ageFrac); }
export const WAVE_CSS = WAVE.map(([, c]) => `rgb(${c.join(",")})`);
// Pacific Tsunami Warning Center threat bands
export const THREATS = {
  major: { color: "#ff5c5c", label: "Over 3 m" }, tsunami: { color: "#ff9a1f", label: "1–3 m" },
  currents: { color: "#ffd84d", label: "0.3–1 m" }, minor: { color: "#a6ecff", label: "Under 0.3 m" },
};

export function terrainColor(t) { return ramp(TERRAIN, t); }
export function fireColor(ageFrac) { return ramp(FIRE, ageFrac); }
export function waterColor(depthFrac) { return ramp(WATER, depthFrac); }
export const FIRE_CSS = FIRE.map(([, c]) => `rgb(${c.join(",")})`);
export const WATER_CSS = WATER.map(([, c]) => `rgb(${c.join(",")})`);
export const TERRAIN_CSS = TERRAIN.map(([, c]) => `rgb(${c.join(",")})`);

/** Everything the layers need, computed once per result. */
export function prepare(result) {
  const g = result.grid;
  const { nx, ny } = g;
  const n = nx * ny;
  const elev = decodeGrid(result.elevation);
  const field = decodeGrid(result.field);
  const nodata = result.field_meta.nodata;
  const dlon = (g.east - g.west) / nx, dlat = (g.north - g.south) / ny;
  const widthM = nx * g.cell_m;

  let lo = Infinity, hi = -Infinity;
  for (let k = 0; k < n; k++) if (elev[k] > 0) { lo = Math.min(lo, elev[k]); hi = Math.max(hi, elev[k]); }
  if (!isFinite(lo)) { lo = 0; hi = 1; }
  // Vertical exaggeration: relief about 7% of the area's width, within 1–25×
  const exaggeration = Math.min(25, Math.max(1, (widthM * 0.07) / Math.max(hi - Math.min(lo, 0), 40)));

  const ocean = result.kind === "tsunami" || result.kind === "cyclone";
  const arrival = result.arrival ? decodeGrid(result.arrival) : null;
  const lon = new Float64Array(n), lat = new Float64Array(n);
  const positions = new Float32Array(n * 3);
  const terrainColors = new Uint8Array(n * 4);
  for (let i = 0; i < ny; i++) {
    for (let j = 0; j < nx; j++) {
      const k = i * nx + j;
      lon[k] = g.west + (j + 0.5) * dlon;
      lat[k] = g.north - (i + 0.5) * dlat;
      const z = Math.max(elev[k], 0) * exaggeration;
      positions[k * 3] = lon[k]; positions[k * 3 + 1] = lat[k]; positions[k * 3 + 2] = z;
      // Hillshade from the north-west
      const ew = (elev[i * nx + Math.min(j + 1, nx - 1)] - elev[i * nx + Math.max(j - 1, 0)]) / (2 * g.cell_m);
      const ns = (elev[Math.max(i - 1, 0) * nx + j] - elev[Math.min(i + 1, ny - 1) * nx + j]) / (2 * g.cell_m);
      const s = Math.min(1.25, Math.max(0.35, 0.82 + (-ew * 0.707 + ns * 0.707) * 3.2));
      if (elev[k] <= 0 && ocean) {
        // Basin-scale runs: shade the sea by depth (the wave speed depends on it)
        const d = Math.min(1, Math.sqrt(-elev[k] / 7000));
        terrainColors.set([lerp(58, 10, d), lerp(102, 28, d), lerp(150, 62, d), 225], k * 4);
      } else if (elev[k] <= 0) {
        terrainColors.set([10, 30, 40, 110], k * 4);
      } else {
        const c = terrainColor((elev[k] - lo) / (hi - lo || 1));
        terrainColors.set([Math.min(255, c[0] * s), Math.min(255, c[1] * s), Math.min(255, c[2] * s), 235], k * 4);
      }
    }
  }
  return { g, n, nx, ny, elev, field, nodata, arrival, lon, lat, positions, terrainColors, exaggeration,
           elevLo: lo, elevHi: hi, cellKm2: (g.cell_m / 1000) ** 2 };
}

/** Area (km²) and indices of the active cells at time t, per simulation kind. */
export function activeAt(prep, result, t) {
  const { field, nodata, n, cellKm2 } = prep;
  let count = 0;
  if (result.kind === "earthquake") {
    const { s_kms } = result.timeline;
    const depth = result.params.depth_km;
    const rs = Math.sqrt(Math.max(0, (s_kms * t) ** 2 - depth ** 2));
    return { radiusKm: rs, pRadiusKm: Math.sqrt(Math.max(0, (result.timeline.p_kms * t) ** 2 - depth ** 2)) };
  }
  for (let k = 0; k < n; k++) if (field[k] !== nodata && field[k] <= t) count++;
  return { areaKm2: count * cellKm2 };
}

/** Storm position and winds at time t (h), interpolated along the track steps. */
export function stormAt(track, t) {
  if (!track?.length) return null;
  if (t <= track[0].t) return track[0];
  for (let i = 1; i < track.length; i++) {
    const a = track[i - 1], b = track[i];
    if (t <= b.t) {
      const k = (t - a.t) / (b.t - a.t || 1);
      const mix = (f) => a[f] + (b[f] - a[f]) * k;
      return { t, lon: mix("lon"), lat: mix("lat"), wind_kmh: mix("wind_kmh"), r_gale_km: mix("r_gale_km"),
               r_hur_km: mix("r_hur_km"), forecast: b.forecast };
    }
  }
  return track[track.length - 1];
}

export function fmtDuration(hours) {
  const h = Math.floor(hours), m = Math.round((hours - h) * 60);
  return m === 60 ? [h + 1, 0] : [h, m];
}

export const fmtPop = (n) =>
  n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n);

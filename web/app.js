/* StormEvents (static / GitHub Pages) — one step: enter a location and everything runs.
   Reads pre-built data from ./api/ (no server). */
"use strict";

// Self-heal after a deploy: Pages lets browsers cache index.html (~10 min) while serving the newest app.js.
// If this script finds an outdated page around it, reload once so the browser revalidates the page.
(function ensureFreshPage() {
  if (document.getElementById("sheet")) { try { sessionStorage.removeItem("se:reloaded"); } catch { /* ignore */ } return; }
  let done = false;
  try { done = sessionStorage.getItem("se:reloaded") === "1"; sessionStorage.setItem("se:reloaded", "1"); } catch { /* ignore */ }
  if (!done) { location.reload(); throw new Error("Outdated page cached; reloading."); }
})();

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 2) => (v == null || isNaN(v) ? "–" : Number(v).toFixed(d));
const shortName = (n) => String(n || "").replace(/ Precip$/i, "");
const API = "api/";
const REPO = "https://github.com/samuelhwang35/lacounty-storm";
const TZ = "America/Los_Angeles";
const POLL_MS = 3 * 60 * 1000;

const C = {
  accent: "#256abf", accentDeep: "#17488a", ink: "#0b1220", ink2: "#434c5b", muted: "#8a93a1", rule: "#e8eaee", lump: "#b8c2ce",
  ramp: ["#a9cbf3", "#7eb0ec", "#4f92e2", "#2f78d0", "#225fae", "#1a4b8c", "#0f3365"],
};
// "in progress" is judged against the viewer's clock, not the build: rain somewhere in the county within the last LIVE_H hours
const LIVE_H = 2;
const isLive = (end) => !!end && Date.now() - new Date(end).getTime() < LIVE_H * 3600e3;
const CFG = { nGauges: 4, farMi: 4, elevDiffFt: 1000, bbox: [33.28, -118.96, 34.83, -117.64], staleH: 3, minDepth: 0.04 };
const DURS = ["1-hr", "6-hr", "12-hr", "24-hr", "48-hr"];       // display labels, everywhere
const DUR_HOURS = { "1-hr": 1, "6-hr": 6, "12-hr": 12, "24-hr": 24, "48-hr": 48 };
const state = {
  gauges: [], gmap: {}, status: null, storms: [], markers: {}, charts: [],
  site: null, siteElev: null, ranked: [], sel: [], siteStorms: [], stormId: null, summary: null, result: null,
  dur: "24-hr", view: "landing", reqId: 0, followLatest: true,
  streams: [], smap: {}, smarkers: {}, streamPeaks: {}, streamId: null, streamBack: "landing",
  metric: (() => { try { return localStorage.getItem("metric") === "depth" ? "depth" : "ri"; } catch { return "ri"; } })(),   // map: recurrence or depth
};

// ------------------------------------------------------------------ helpers
const cache = new Map();
async function getJSON(path) {
  if (cache.has(path)) return cache.get(path);
  const p = fetch(API + path, { cache: "no-cache" }).then((r) => { if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`); return r.json(); });
  cache.set(path, p);
  p.catch(() => cache.delete(path));
  return p;
}
function hint(el, msg, err = false) { el.textContent = msg || ""; el.classList.toggle("err", !!err); }
function busy(btn, on) { if (!btn) return; btn.classList.toggle("busy", on); btn.disabled = on; }
function ago(iso) {
  if (!iso) return "never";
  const m = (Date.now() - new Date(iso).getTime()) / 60000;
  if (m < 1) return "just now";
  if (m < 60) return `${Math.round(m)} min ago`;
  if (m < 48 * 60) return `${Math.round(m / 60)} h ago`;
  return `${Math.round(m / 1440)} d ago`;
}
function note(level, msg) {
  const ic = { warn: "!", error: "×", info: "i" }[level] || "i";
  return `<div class="note ${esc(level)}"><span class="ic">${ic}</span><div>${esc(msg)}</div></div>`;
}
function tlabel(iso, withDate = true) {
  return new Date(iso).toLocaleString("en-US", { timeZone: TZ, ...(withDate ? { month: "short", day: "numeric" } : {}), hour: "numeric", minute: "2-digit" });
}
function dparts(iso) {
  const d = new Date(iso);
  return { day: d.toLocaleString("en-US", { timeZone: TZ, day: "numeric" }), mon: d.toLocaleString("en-US", { timeZone: TZ, month: "short" }),
    key: d.toLocaleDateString("en-US", { timeZone: TZ }) };
}
function evRange(a, b) { return `${tlabel(a)} → ${dparts(a).key === dparts(b).key ? tlabel(b, false) : tlabel(b)}`; }
function dateRange(a, b) {
  const o = { timeZone: TZ, month: "short", day: "numeric" };
  const A_ = new Date(a).toLocaleDateString("en-US", o), B_ = new Date(b).toLocaleDateString("en-US", { ...o, year: "numeric" });
  return dparts(a).key === dparts(b).key ? B_ : `${A_} – ${B_}`;
}
function niceT(t) { return t < 10 ? (Math.round(t * 10) / 10).toString() : t < 100 ? Math.round(t).toString() : (Math.round(t / 10) * 10).toLocaleString("en-US"); }

// ------------------------------------------------------------------ recurrence: one number + annual exceedance probability
// "rank" = interpolated NOAA return period in years (fraction of the 1-yr depth when below 1-yr; -1 = no data).
const rankOf = (ri) => (!ri ? -1 : ri.value != null ? ri.value : ri.pct_1yr != null ? (ri.pct_1yr / 100) * 0.999 : -1);
function riText(r) { return r == null || r < 0 ? "–" : r < 1 ? "< 1-yr" : r >= 1000 ? "> 1,000-yr" : `≈ ${niceT(r)}-yr`; }
// annual exceedance probability, standard engineering convention: AEP = 1/T (25-yr = 4%, 100-yr = 1%)
const aepPct = (r) => 100 / r;
function aepText(r) {
  if (r == null || r < 0) return "";
  if (r < 1) return "";
  if (r >= 1000) return "< 0.1% AEP";
  const p = aepPct(r);
  return `${p >= 10 ? Math.round(p) : Math.max(0.1, Math.round(p * 10) / 10)}% AEP`;
}
function headlineFor(r, dur) {
  if (r < 0) return "No data";
  if (r < 1) return `Below a <em>1-year</em> ${dur}storm`;
  if (r >= 1000) return `Beyond NOAA's <em>1,000-year</em> ${dur}depth`;
  return `≈ <em>${niceT(r)}-year</em> ${dur}storm`;
}

// continuous color scale on log(return period), 1 → 1,000 yr, interpolated in OKLab; one blue hue, light → dark
const RI_STOPS = [[1, "#dce8f6"], [2, "#a9cbf3"], [10, "#4f92e2"], [25, "#256abf"], [100, "#17488a"], [1000, "#0b1220"]];
const NODATA = "#c9ced5";
const _hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16) / 255);
const _lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
const _gam = (c) => (c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055);
function toLab(h) {
  const [r, g, b] = _hex(h).map(_lin);
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b), m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b),
    s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  return [0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s, 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s, 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s];
}
function fromLab([L, a, b]) {
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3, m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3, s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
  return "#" + [4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s, -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s, -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s]
    .map((c) => Math.round(255 * Math.min(1, Math.max(0, _gam(c)))).toString(16).padStart(2, "0")).join("");
}
const LAB_STOPS = RI_STOPS.map(([t, h]) => [Math.log10(t), toLab(h)]);
function colorAt(f) {                                          // f = 0..1 along the shared ramp
  const x = 3 * Math.max(0, Math.min(1, f));
  for (let i = 1; i < LAB_STOPS.length; i++) if (x <= LAB_STOPS[i][0]) {
    const [x0, a] = LAB_STOPS[i - 1], [x1, b] = LAB_STOPS[i], t = (x - x0) / (x1 - x0);
    return fromLab(a.map((v, k) => v + t * (b[k] - v)));
  }
  return RI_STOPS[RI_STOPS.length - 1][1];
}
function riColor(r) {
  if (r == null || r < 0) return NODATA;
  return colorAt(Math.log10(Math.max(r, 1)) / 3);               // below the 1-yr depth = the light end of the bar
}
// depth mode: the same ramp on a fixed, linear scale per duration, so a color means the same depth in every storm
const DEPTH_MAX = { "1-hr": 2, "6-hr": 4, "12-hr": 8, "24-hr": 12, "48-hr": 16, Total: 20 };
const depthMax = (dur = state.dur) => DEPTH_MAX[dur] || 12;
function depthColor(d) { return d == null ? NODATA : colorAt(d / depthMax()); }
const riPos = (r) => Math.max(0, Math.min(1, Math.log10(Math.max(r, 1)) / 3));   // 0..1 along the 1 → 1,000-yr scale
const RI_GRADIENT = `linear-gradient(90deg, ${Array.from({ length: 13 }, (_, i) => `${riColor(10 ** (i / 4))} ${((100 * i) / 12).toFixed(1)}%`).join(", ")})`;
const RI_TICKS = [[1, "≤1"], [2, "2"], [10, "10"], [25, "25"], [100, "100"], [1000, "1,000+"]];
function scaleHTML(ticks, cls = "", pos = null, color = "") {   // ticks: [[0..1, label]]; optional marker at pos
  const mark = pos != null ? `<i class="mk" style="left:${(100 * pos).toFixed(1)}%;background:${color}"></i>` : "";
  return `<div class="ramp ${cls}"><div class="rbar" style="background:${RI_GRADIENT}">${mark}</div>
    <div class="tks">${ticks.map(([p, l]) => `<span style="left:${(100 * p).toFixed(1)}%">${l}</span>`).join("")}</div></div>`;
}
function rampHTML(r, cls = "") {   // return-period scale: map legend (no marker) and the meter under each value (marker)
  return scaleHTML(RI_TICKS.map(([t, l]) => [riPos(t), l]), cls, r != null && r >= 0 ? riPos(r) : null, riColor(r));
}
function depthRampHTML(cls = "") {
  const max = depthMax();
  return scaleHTML([0, 0.25, 0.5, 0.75, 1].map((f) => [f, f === 1 ? `${max}+` : String(+(f * max).toFixed(2))]), cls);
}
function badgeHTML(bg, text) {
  const light = toLab(bg)[0] > 0.6;
  return `<span class="badge" style="background:${bg};border-color:${light ? "var(--rule)" : bg};color:${light ? "var(--ink)" : "#fff"}">${esc(text)}</span>`;
}
const riBadge = (r) => badgeHTML(riColor(r), riText(r));
function haversineMi(a, b, c, d) {
  const R = 3958.8, r = Math.PI / 180, dp = (c - a) * r, dl = (d - b) * r;
  const h = Math.sin(dp / 2) ** 2 + Math.cos(a * r) * Math.cos(c * r) * Math.sin(dl / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
}
const disp = (d) => d.display || d.duration;

// ------------------------------------------------------------------ map
const map = L.map("map", { zoomControl: false }).setView([34.15, -118.3], 9);
const isDesktop = () => window.matchMedia("(min-width: 901px)").matches;
const zoomCtl = L.control.zoom({ position: "topright" }).addTo(map);
// Sentinel-2 mosaic: seamless coast-to-ocean for the regional view, and the fill under USGS (which has no ocean tiles and a few holes)
L.tileLayer("https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless_3857/default/g/{z}/{y}/{x}.jpg",
  { maxZoom: 20, maxNativeZoom: 14, attribution: 'Sentinel-2 cloudless by <a href="https://s2maps.eu" target="_blank" rel="noopener">EOX</a> (Copernicus Sentinel data 2016)' }).addTo(map);
L.tileLayer("https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
  { minZoom: 12, maxZoom: 20, maxNativeZoom: 16, attribution: "Imagery: USGS The National Map" }).addTo(map);
const scaleCtl = L.control.scale({ imperial: true, metric: false, position: "bottomleft" }).addTo(map);
// desktop: the results panel occupies the right side, so zoom + credits live bottom-left; phones keep top-right
function placeControls() {
  // Leaflet stacks later-placed controls above earlier ones: credits along the very bottom, then scale, then zoom
  map.attributionControl.setPosition(isDesktop() ? "bottomleft" : "bottomright");
  scaleCtl.setPosition("bottomleft");
  zoomCtl.setPosition(isDesktop() ? "bottomleft" : "topright");
}
placeControls();

// Hybrid labels: OpenStreetMap vector tiles (OpenFreeMap) rendered client-side by MapLibre GL.
const LABEL_LAYERS = {
  label_city_capital: 1, label_city: 1, label_town: 1, label_village: 1, label_other: 1,
  "highway-name-major": 1, "highway-name-minor": 1, "highway-shield-us-interstate": 1, road_shield_us: 1,
  water_name_point_label: 1, water_name_line_label: 1, airport: 1,
};
(async function addLabels() {
  try {
    const style = await (await fetch("https://tiles.openfreemap.org/styles/liberty")).json();
    style.layers = style.layers.filter((l) => LABEL_LAYERS[l.id]).map((l) => {
      if (!/shield/.test(l.id)) l.paint = { ...(l.paint || {}), "text-color": l.id.startsWith("water") ? "#d6e7ff" : "#ffffff",
        "text-halo-color": "rgba(8, 12, 20, 0.85)", "text-halo-width": 1.4, "text-halo-blur": 0.4 };
      if (l.id === "label_other") l.minzoom = Math.max(l.minzoom || 0, 13);
      if (l.id === "highway-name-minor") l.minzoom = Math.max(l.minzoom || 0, 15);
      return l;
    });
    style.sources = { openmaptiles: style.sources.openmaptiles };
    map.createPane("labels");
    map.getPane("labels").style.zIndex = 350;
    map.getPane("labels").style.pointerEvents = "none";
    L.maplibreGL({ style, pane: "labels", interactive: false,
      attribution: '<a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a> © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>' }).addTo(map);
  } catch (e) { console.warn("Labels unavailable:", e); }
})();

// major flood-control channels (LA County LSPC, simplified; static file): thin cyan lines under the gauges and labels
(async () => {
  try {
    const gj = await (await fetch("channels.geojson")).json();
    map.createPane("channels");
    map.getPane("channels").style.zIndex = 340;
    L.geoJSON(gj, { pane: "channels", style: { color: "#7fd8ff", weight: 1.8, opacity: 0.9, lineCap: "round" },
      attribution: "Channels: LA County LSPC",
      onEachFeature: (f, layer) => { if (f.properties.name) layer.bindTooltip(esc(f.properties.name), { sticky: true, direction: "top", className: "chan-tip" }); else layer.options.interactive = false; } }).addTo(map);
  } catch (e) { console.warn("Channels unavailable:", e); }
})();

// LA County boundary (static file, Census cartographic boundary): a quiet dashed line above the labels, below the gauges
(async () => {
  try {
    const gj = await (await fetch("la-county.geojson")).json();
    map.createPane("boundary");
    map.getPane("boundary").style.zIndex = 360;
    map.getPane("boundary").style.pointerEvents = "none";
    const opts = { pane: "boundary", interactive: false, fill: false };
    L.geoJSON(gj, { ...opts, style: { color: "#0b1220", weight: 4, opacity: 0.35 } }).addTo(map);                       // halo
    L.geoJSON(gj, { ...opts, style: { color: "#ffffff", weight: 1.6, opacity: 0.9, dashArray: "7 5" },
      attribution: "Boundary: US Census Bureau" }).addTo(map);
  } catch (e) { console.warn("County boundary unavailable:", e); }
})();

let siteMarker = null;
const linkLayer = L.layerGroup().addTo(map);
const siteIcon = L.divIcon({ className: "", html: '<div class="site-pin"></div>', iconSize: [20, 20], iconAnchor: [10, 10] });

// ------------------------------------------------------------------ countywide coloring (always on)
function rowFor(id) { return state.summary ? state.summary._rows.get(id) : null; }
const depthMode = () => state.metric === "depth";
const durName = (d = state.dur) => (d === "Total" ? "Storm total" : d);
// the value the map shows for a gauge row: max depth (+ return period) at the chosen duration, or the storm total
function valOf(row) {
  if (!row) return null;
  if (state.dur === "Total") return row.total_in != null ? { depth: row.total_in, rank: -1 } : null;
  return (row.by && row.by[state.dur]) || null;
}
const fillFor = (v) => (!v ? NODATA : depthMode() ? depthColor(v.depth) : riColor(v.rank ?? -1));
const badgeFor = (v) => (depthMode() ? badgeHTML(depthColor(v.depth), `${fmt(v.depth)} in`) : riBadge(v.rank));
function colorMap() {
  const sel = state.sel, primary = sel[0];
  for (const [id, m] of Object.entries(state.markers)) {
    const row = rowFor(id), v = valOf(row);
    const fill = fillFor(v);
    const isP = id === primary;                                // only the gauge shown in the panel is highlighted
    m.setStyle({ radius: isP ? 10 : 6, color: isP ? C.ink : "#ffffff", weight: isP ? 3.5 : 1.5, fillColor: fill, fillOpacity: 1 });
    m.setTooltipContent(tipHTML(id));
    if (isP) m.bringToFront();
  }
}
function tipHTML(id) {
  const g = state.gmap[id], row = rowFor(id), v = valOf(row);
  if (!v) return `<b>${esc(shortName(g.name))}</b><br>No data for this storm`;
  const body = state.dur === "Total" ? `Storm total: <b>${fmt(v.depth)} in</b>`
    : depthMode() ? `${state.dur}: <b>${fmt(v.depth)} in</b> · ${esc(riText(v.rank))}<br>Storm total ${fmt(row.total_in)} in`
    : `${state.dur}: <b>${esc(riText(v.rank))}</b> <span class="tip-aep">${esc(aepText(v.rank))}</span> · ${fmt(v.depth)} in<br>Storm total ${fmt(row.total_in)} in`;
  return `<b>${esc(shortName(g.name))}</b><br>${body}`;
}
function renderLegend() {
  const dm = depthMode();
  $("metricSeg").innerHTML = [["ri", "Recurrence interval", "Recurrence"], ["depth", "Rainfall depth", "Depth"]].map(([k, l, s]) =>
    `<button type="button" role="radio" aria-checked="${state.metric === k}" data-m="${k}"><span class="l">${l}</span><span class="s">${s}</span></button>`).join("");
  $("metricSeg").querySelectorAll("button").forEach((b) => (b.onclick = () => setMetric(b.dataset.m)));
  $("durSeg").innerHTML = (dm ? [...DURS, "Total"] : DURS).map((d) =>
    `<button type="button" role="radio" aria-checked="${d === state.dur}" data-d="${d}">${d === "Total" ? "Total" : d.replace("-hr", " hr")}</button>`).join("");
  $("durSeg").querySelectorAll("button").forEach((b) => (b.onclick = () => setDuration(b.dataset.d)));
  $("legendCap").innerHTML = state.dur === "Total" ? `Storm total · <b>depth, inches</b>`
    : `Max ${state.dur} rain · <b>${dm ? "depth, inches" : "recurrence interval, years"}</b>`;
  $("legendBins").innerHTML = dm ? depthRampHTML("legend-ramp") : rampHTML(null, "legend-ramp");
}
function setMetric(m) {
  state.metric = m;
  try { localStorage.setItem("metric", m); } catch {}
  if (m === "ri" && state.dur === "Total") state.dur = "24-hr";   // storm total has no NOAA return period
  renderLegend();
  colorMap();
  rerenderPanel();
  placeToggle();
}
function setDuration(d) {
  state.dur = d;
  renderLegend();
  colorMap();
  rerenderPanel();
}
// the panel follows the map's mode (recurrence / depth) and duration
function rerenderPanel() {
  if (state.view === "landing") renderLanding();
  else if (state.view === "site" && state.result) renderResults(state.result, state.result);
}

// gauge popups: numbers for the current storm + "Open detailed view" (that gauge's analysis in the results panel; never moves the site)
function popupHTML(id) {
  const vd = state.dur === "Total" ? "24-hr" : state.dur;
  const g = state.gmap[id], row = rowFor(id), v = row && row.by && row.by[vd];
  return `<div class="gpop"><div class="t">${esc(shortName(g.name))}</div>
    <div class="m">ID ${esc(g.id)}${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}${state.site ? ` · ${fmt(haversineMi(state.site.lat, state.site.lon, g.lat, g.lon), 1)} mi from site` : ""}</div>
    ${row ? `<div class="g"><span>Storm total</span><b>${fmt(row.total_in)} in</b><span>${vd}</span><b>${!v ? "–" : depthMode() ? `${fmt(v.depth)} in <small>${esc(riText(v.rank))}</small>` : `${esc(riText(v.rank))} <small>${esc(aepText(v.rank))}</small>`}</b><span>Rarest</span><b>${esc(riText(row.worst_rank))} · ${esc(row.worst_duration)}</b></div>` : `<div class="m">No record for this storm.</div>`}
    <button class="btn btn-sm" type="button" data-view="${esc(id)}">Open detailed view</button></div>`;
}
map.on("popupopen", (e) => {
  const el = e.popup.getElement();
  el.querySelector("[data-view]")?.addEventListener("click", (ev) => { map.closePopup(); showGauge(ev.currentTarget.dataset.view); });
  el.querySelector("[data-stream]")?.addEventListener("click", (ev) => { map.closePopup(); showStream(ev.currentTarget.dataset.stream); });
});

// ------------------------------------------------------------------ stream gauges (v2): triangles, popup, detailed view
const FLOOD_KEYS = ["action", "minor", "moderate", "major"];
const FLOOD_NAME = { action: "action stage", minor: "minor flood stage", moderate: "moderate flood stage", major: "major flood stage" };
const cap1 = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const cfs = (v) => `${Math.round(v).toLocaleString("en-US")} cfs`;
const streamIcon = (sel) => L.divIcon({ className: "stream-ico" + (sel ? " sel" : ""), iconSize: sel ? [26, 26] : [20, 20], iconAnchor: sel ? [13, 16] : [10, 13],
  html: '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 2.5 18.2 17H1.8z"/></svg>' });
const peakOf = (id) => (state.streamPeaks ? state.streamPeaks[id] : null);
// flood stages are only compared with NWS stage (same sensor and datum)
function floodLine(p, g) {
  if (!p || p.peak_stage == null || p.stage_src !== "NWS" || !g.flood || !Object.keys(g.flood).length) return "";
  if (p.category === "below") {
    const k = FLOOD_KEYS.find((x) => g.flood[x] != null);
    return `${fmt(g.flood[k] - p.peak_stage, 1)} ft below ${FLOOD_NAME[k]} (${fmt(g.flood[k], 1)} ft)`;
  }
  return p.category ? `Reached ${FLOOD_NAME[p.category]} (${fmt(g.flood[p.category], 1)} ft)` : "";
}
function streamTip(id) {
  const g = state.smap[id], p = peakOf(id);
  if (!p) return `<b>${esc(g.name)}</b><br>Stream gauge · no data for this storm`;
  const bits = [p.peak_flow != null ? cfs(p.peak_flow) : null, p.peak_stage != null ? `${fmt(p.peak_stage)} ft` : null].filter(Boolean).join(" · ");
  return `<b>${esc(g.name)}</b><br>Peak ${bits}`;
}
function streamPopup(id) {
  const g = state.smap[id], p = peakOf(id), fl = floodLine(p, g);
  const ids = [g.nwps && `NWS ${g.nwps}`, g.dpw && `DPW ${g.dpw}`, g.usgs && `USGS ${g.usgs}`].filter(Boolean).join(" · ");
  const body = !p ? `<div class="m">No record for this storm.</div>`
    : `<div class="g">${p.peak_flow != null ? `<span>Peak flow</span><b>${cfs(p.peak_flow)} <small>${esc(tlabel(p.t_flow))}</small></b>` : ""}${p.peak_stage != null ? `<span>Peak stage</span><b>${fmt(p.peak_stage)} ft <small>${esc(tlabel(p.t_stage))}</small></b>` : ""}</div>` +
      (fl ? `<div class="m">${esc(fl)}</div>` : "") +
      (p.flags && p.flags.length ? `<div class="m warn">${p.flags.length === 1 ? esc(p.flags[0].msg) : `${p.flags.length} data-quality notes`}</div>` : "");
  return `<div class="gpop"><div class="t">${esc(g.name)}</div><div class="m">Stream gauge · ${esc(ids)}</div>${body}
    ${p ? `<button class="btn btn-sm" type="button" data-stream="${esc(id)}">Open detailed view</button>` : ""}</div>`;
}
function drawStreamMarkers() {
  for (const g of state.streams) {
    const m = L.marker([g.lat, g.lon], { icon: streamIcon(false), keyboard: true, title: g.name, riseOnHover: true }).addTo(map);
    m.bindTooltip(() => streamTip(g.id), { direction: "top", offset: [0, -10] });
    m.bindPopup(() => streamPopup(g.id), { maxWidth: 300 });
    state.smarkers[g.id] = m;
  }
}
// the published stream list can change between builds (a gauge gains or loses flow): redraw markers if it did
async function refreshStreams() {
  const list = await getJSON("streams.json").catch(() => null);
  if (!list) return;
  const ids = (a) => a.map((g) => g.id).sort().join(",");
  state.smap = {};
  list.forEach((g) => (state.smap[g.id] = g));
  if (ids(list) === ids(state.streams)) { state.streams = list; return; }
  Object.values(state.smarkers).forEach((m) => m.remove());
  state.smarkers = {};
  state.streams = list;
  drawStreamMarkers();
  styleStreams();
}
function styleStreams() {
  for (const [id, m] of Object.entries(state.smarkers)) {
    const sel = state.view === "stream" && state.streamId === id;
    m.setIcon(streamIcon(sel));
    m.setOpacity(peakOf(id) ? 1 : 0.5);
    m.setZIndexOffset(sel ? 900 : 0);
  }
}
async function showStream(id, opts = {}) {
  const g = state.smap[id];
  if (!g || !state.stormId) return;
  if (state.view !== "stream") state.streamBack = (state.view === "site" || (state.view === "forecast" && state.site)) && state.result ? "site" : "landing";
  state.view = "stream";
  state.streamId = id;
  styleStreams();
  if (opts.expand !== false) setSheet("full");
  const token = ++state.reqId, sid = state.stormId;
  if (!opts.silent) $("results").innerHTML = `<p class="hint" style="font-size:14px">Loading ${esc(g.name)}…</p>`;
  const [d, rain] = await Promise.all([getJSON(`storm/${sid}/stream/${id}.json`).catch(() => null),
    g.rain_gauge ? getJSON(`storm/${sid}/${g.rain_gauge}.json`).catch(() => null) : null]);
  if (token !== state.reqId) return;
  renderStream(g, d, rain);
  writePermalink();
}
function leaveStream() {
  state.streamId = null;
  if (state.streamBack === "site" && state.result) { state.view = "site"; renderResults(state.result, state.result); writePermalink(); }
  else { history.replaceState(null, "", location.pathname + location.search); showLanding(); }
  styleStreams();
}
function renderStream(g, d, rain) {
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  const s = state.summary;
  const bar = `<div class="bar"><button class="btn btn-sm" id="btnBack" type="button">← Back</button><span class="ev">${esc(dateRange(s.start, s.end))}</span><span class="grow"></span>
    <button class="btn btn-sm" id="btnCopy" type="button">${linkIcon}Copy link</button><button class="btn btn-sm" id="btnDl" type="button">Download data</button></div>`;
  if (!d) {
    setPeek(`<span class="peek-k">Stream gauge</span><span class="peek-h">${esc(g.name)}</span><span class="peek-s">No record for this storm</span>`);
    $("results").innerHTML = bar + note("info", "No record at this gauge for this storm.");
    bindStreamBar(g, d);
    return;
  }
  const hasStage = d.peak_stage != null, hasFlow = d.peak_flow != null;
  // flow leads; stage (and how it compares with NWS flood stages) follows
  const head = hasFlow ? `Peak <em>${cfs(d.peak_flow)}</em>` : `Peak <em>${fmt(d.peak_stage)} ft</em>`;
  const fl = floodLine(d, g);
  const fact = [tlabel(hasFlow ? d.t_flow : d.t_stage), g.name].join(" · ");
  const stages = d.stage_src === "NWS" ? FLOOD_KEYS.filter((k) => g.flood && g.flood[k] != null) : [];
  const figs = [...(hasFlow && hasStage ? [["Peak stage", `${fmt(d.peak_stage)} ft`]] : []), ...stages.slice(0, 2).map((k) => [cap1(FLOOD_NAME[k]), `${fmt(g.flood[k], 1)} ft`])];
  setPeek(`<span class="peek-k">Stream gauge · flow</span><span class="peek-h">${head}</span><span class="peek-s">${esc(g.name)} · ${esc(dateRange(s.start, s.end))}</span>`);
  const hy = rain && rain.hyetograph && rain.hyetograph.length ? rain.hyetograph : null;
  let html = bar + `<div class="hero fade-in"><div><h1 id="hHead">${head}</h1><p class="aep-line">${esc(fact)}</p>
      ${figs.length ? `<div class="keyfigs">${figs.map(([k, v]) => `<div><span>${k}</span><b>${v}</b></div>`).join("")}</div>` : ""}
      ${fl ? `<p class="stage-note">${esc(fl)}</p>` : ""}</div></div>`;
  html += `<section class="sec">${secHead("", "Over the storm")}<div class="charts">
      ${hasFlow ? `<div class="fig"><h4>Flow (cfs)</h4><div class="canvaswrap"><canvas id="cFlow"></canvas></div></div>` : ""}
      ${hasStage ? `<div class="fig"><h4>Stage (ft)</h4><div class="canvaswrap"><canvas id="cStage"></canvas></div></div>` : ""}
      ${hy ? `<div class="fig"><h4>Rainfall at ${esc(shortName(rain.name))} (in per 15 min)</h4><div class="canvaswrap short"><canvas id="cRain"></canvas></div></div>` : ""}
    </div></section>`;
  const dq = [...(d.flags || []).map((f) => note(f.level, f.msg)), ...(d.notes || []).map((m) => note("info", m))];
  if (dq.length) html += `<section class="sec">${secHead("", "Data quality")}<div class="notes-box">${dq.join("")}</div></section>`;
  const name = (x) => (x === "DPW" ? "LA County DPW (provisional)" : `NWS${g.agency ? ` (${g.agency})` : ""}`);
  const srcText = (x) => (!x ? "" : x.includes("+") ? `${name(x.split(" + ")[0])}, gaps filled from ${x.split(" + ")[1] === "DPW" ? "LA County DPW" : "NWS"}` : name(x));
  const src = [hasFlow && `Flow: ${srcText(d.flow_src)}`, hasStage && `Stage: ${srcText(d.stage_src)}`].filter(Boolean).join(" · ");
  html += `<footer class="foot">${esc(src)} · 6 h before to 24 h after the storm · <a href="${REPO}" target="_blank" rel="noopener">Source &amp; method</a></footer>`;
  $("results").innerHTML = html;
  $("sheetBody").scrollTop = 0;
  bindStreamBar(g, d);
  drawStreamCharts(g, d, hy);
}
function bindStreamBar(g, d) {
  $("btnBack").onclick = leaveStream;
  $("btnCopy").onclick = (e) => copyLink(e.currentTarget);
  $("btnDl").onclick = () => {
    if (!d) return;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify({ generated: new Date().toISOString(), source: REPO, permalink: location.href, gauge: g, ...d }, null, 2)], { type: "application/json" }));
    a.download = `stream-${g.id}-${d.storm}.json`;
    a.click();
    URL.revokeObjectURL(a.href);
  };
}
// stage, flow and rainfall share one time axis (the storm window), so peaks and lag line up
function drawStreamCharts(g, d, hy) {
  const [w0, w1] = d.window.map((t) => new Date(t).getTime());
  const T = d.t.map((t) => new Date(t).getTime());
  const span = w1 - w0, stepH = span > 72 * 3600e3 ? 24 : span > 36 * 3600e3 ? 12 : 6;
  const pacOffset = (ms) => { const p = new Date(ms).toLocaleString("en-US", { timeZone: TZ, hour12: false }); return Date.parse(p.replace(", 24:", ", 00:") + " UTC") - ms; };
  const hourTicks = () => {
    const out = [], first = Math.ceil((w0 + pacOffset(w0)) / (stepH * 3600e3)) * stepH * 3600e3;   // first whole step, Pacific wall time
    for (let lt = first; ; lt += stepH * 3600e3) { const ms = lt - pacOffset(lt); if (ms > w1) break; if (ms >= w0) out.push({ value: ms }); }
    return out;
  };
  const fmtX = (v) => {
    const h = Number(new Date(v).toLocaleString("en-US", { timeZone: TZ, hour: "numeric", hour12: false })) % 24;
    return h === 0 ? new Date(v).toLocaleString("en-US", { timeZone: TZ, month: "short", day: "numeric" })
      : new Date(v).toLocaleString("en-US", { timeZone: TZ, hour: "numeric" });
  };
  const xAxis = () => ({ type: "linear", min: w0, max: w1, grid: { display: false }, border: { color: C.ink },
    afterBuildTicks: (ax) => { ax.ticks = hourTicks(); }, ticks: { maxRotation: 0, autoSkip: false, callback: fmtX } });
  const title = (c) => tlabel(new Date(c[0].parsed.x).toISOString());
  const line = (canvas, pts, unit, extra = []) => {
    const o = baseOpts();
    o.scales.x = xAxis();
    o.scales.y.beginAtZero = unit === "cfs";
    o.interaction = { mode: "nearest", intersect: false, axis: "x" };
    o.layout = { padding: { right: extra.length ? 78 : 8, top: 6 } };
    o.plugins.tooltip.callbacks = { title, label: (c) => c.dataset.tip || `${c.parsed.y.toLocaleString("en-US", { maximumFractionDigits: 2 })} ${unit}` };
    state.charts.push(new Chart($(canvas), { type: "line", options: o, plugins: [endLabels],
      data: { datasets: [{ data: pts, borderColor: C.accent, borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0.1, spanGaps: 35 * 60e3 }, ...extra] } }));
  };
  if (d.peak_stage != null) {
    const stages = d.stage_src === "NWS" ? FLOOD_KEYS.filter((k) => g.flood && g.flood[k] != null) : [];
    const extra = stages.map((k) => ({ data: [{ x: w0, y: g.flood[k] }, { x: w1, y: g.flood[k] }], borderColor: k === "action" ? C.muted : C.ink,
      borderDash: [5, 4], borderWidth: 1.2, pointRadius: 0, pointHitRadius: 0, endLabel: `${cap1(k)} ${fmt(g.flood[k], 1)}`, tip: `${cap1(FLOOD_NAME[k])} ${fmt(g.flood[k], 1)} ft` }));
    line("cStage", T.map((x, i) => ({ x, y: d.stage[i] })).filter((p) => p.y != null), "ft", extra);
  }
  if (d.peak_flow != null) line("cFlow", T.map((x, i) => ({ x, y: d.flow[i] })).filter((p) => p.y != null), "cfs");
  if (hy && $("cRain")) {
    const o = baseOpts();
    o.scales.x = xAxis();
    o.plugins.tooltip.callbacks = { title, label: (c) => `${c.parsed.y.toFixed(2)} in` };
    state.charts.push(new Chart($("cRain"), { type: "line", options: o,
      data: { datasets: [{ data: hy.map((b) => ({ x: new Date(b.t).getTime(), y: b.depth_in })), stepped: "after", fill: true,
        backgroundColor: "rgba(37,106,191,.22)", borderColor: C.accent, borderWidth: 1, pointRadius: 0 }] } }));
  }
}

// ------------------------------------------------------------------ boot
async function boot() {
  try {
    const [gauges, status, storms] = await Promise.all([getJSON("gauges.json"), getJSON("status.json"), getJSON("storms.json")]);
    state.gauges = gauges; state.status = status; state.storms = storms;
    gauges.forEach((g) => (state.gmap[g.id] = g));
    for (const g of gauges) {
      const m = L.circleMarker([g.lat, g.lon], { radius: 6, color: "#fff", weight: 1.5, fillColor: NODATA, fillOpacity: 1 }).addTo(map);
      m.bindTooltip(tipHTML(g.id), { direction: "top", offset: [0, -4] });
      m.bindPopup(() => popupHTML(g.id), { maxWidth: 280 });
      m.on("click", (e) => L.DomEvent.stopPropagation(e));
      state.markers[g.id] = m;
    }
    state.streams = await getJSON("streams.json").catch(() => []);
    state.streams.forEach((g) => (state.smap[g.id] = g));
    drawStreamMarkers();
    renderLegend();
    placeToggle();
    renderStatus();
    if (!(await applyPermalink())) await showLanding();
    setInterval(poll, POLL_MS);
  } catch (e) {
    $("results").innerHTML = note("error", "Could not load the data files: " + e.message);
  }
}
function renderStatus() {
  const s = state.status, c = s.collector || {};
  const chip = $("archiveChip");
  chip.classList.toggle("live", !!c.last_run_utc && (Date.now() - new Date(c.last_run_utc)) < 30 * 60000);
  $("archiveText").textContent = `Latest data ${ago(s.data_as_of_utc)}`;
  chip.title = `Public archive: ${s.n_gauges} gauges, ${s.n_records.toLocaleString()} records since ${s.archive_start ? tlabel(s.archive_start) : "–"}\n` +
    `${s.n_storms} storms detected (${s.dry_gap_h}-h dry gap)\nCollector checks DPW every 10 min; last run ${ago(c.last_run_utc)} (${c.last_mode || "–"})`;
}
async function loadStorm(sid) {
  const s = await getJSON(`storm/${sid}/summary.json`);
  s._rows = new Map(s.gauges.map((r) => [r.id, r]));
  state.stormId = sid;
  state.summary = s;
  state.streamPeaks = state.streams.length ? await getJSON(`storm/${sid}/streams.json`).catch(() => ({})) : {};
  colorMap();
  styleStreams();
  return s;
}

// ------------------------------------------------------------------ landing: latest storm, live
async function showLanding() {
  state.view = "landing";
  if (!state.storms.length) { $("results").innerHTML = note("info", "No storms in the archive yet."); return; }
  await loadStorm(state.storms[0].id);
  if (state.view === "landing") renderLanding();              // the forecast may have been opened meanwhile
}
function renderLanding() {
  const s = state.summary, st = state.storms[0];
  if (!s) return;
  styleStreams();
  const dm = depthMode(), isTotal = state.dur === "Total";
  // rank gauges by the active metric: rarest (return period) or wettest (absolute depth)
  const rows = s.gauges.map((r) => ({ r, v: valOf(r) })).filter((x) => x.v)
    .sort((a, b) => (dm ? b.v.depth - a.v.depth : b.v.rank - a.v.rank));
  const top = rows[0] && rows[0].r, tv = rows[0] && rows[0].v;
  const tr = tv ? tv.rank : -1, word = dm ? "wettest" : "rarest";
  const headline = !tv ? "Latest storm"
    : dm ? `Up to <em>${fmt(tv.depth)} in</em> ${isTotal ? "storm total" : `of ${state.dur} rain`}`
    : tr >= 1000 ? `Beyond NOAA's <em>1,000-year</em> ${state.dur} depth`
    : tr < 1 ? `Below <em>1-year</em> ${state.dur} rain` : `Up to <em>≈ ${niceT(tr)}-year</em> ${state.dur} rain`;
  // one fact line: the number that isn't in the headline · where · when
  const fact = !tv ? "" : [dm ? (isTotal ? "" : riText(tr)) : (tr >= 1 ? aepText(tr) : ""), shortName(top.name), dateRange(s.start, s.end)].filter(Boolean).join(" · ");
  const shown = rows.slice(0, 5);
  const max = Math.max(0.01, ...shown.map((x) => x.v.depth));
  setPeek(`<span class="peek-k">Latest storm${isLive(s.end) ? " · live" : ""}</span><span class="peek-h">${headline}</span><span class="peek-s">${esc(dateRange(s.start, s.end))}${top ? ` · ${word} at ${esc(shortName(top.name))}` : ""}</span>`);
  $("results").innerHTML = `<div class="landing fade-in">
    <div class="hero"><div><h1>${headline}</h1>${fact ? `<p class="aep-line">${esc(fact)}</p>` : ""}</div></div>
    <section class="sec">${secHead("", `${dm ? "Wettest" : "Rarest"} gauges · ${durName()}`)}
      <div class="wet">${shown.map(({ r, v }) => `<span class="nm" data-g="${esc(r.id)}">${esc(shortName(r.name))}</span><span class="b"><span style="width:${(100 * v.depth) / max}%"></span></span>${badgeFor(v)}`).join("")}</div>
    </section>
    ${footLine()}
  </div>`;
  $("results").querySelectorAll(".nm").forEach((el) => (el.onclick = () => {
    const g = state.gmap[el.dataset.g];
    runSite(g.lat, g.lon, { label: `At ${shortName(g.name)}`, storm: st.id, gauge: g.id });
  }));
}

// ------------------------------------------------------------------ location input
function parseCoords(text) {
  const s = text.trim(), warn = [];
  const nums = (s.match(/-?\d+(?:\.\d+)?/g) || []).map(Number);
  let lat, lon;
  if (/[°'"NSEWnsew]/.test(s) && nums.length >= 6) {
    const dms = (d, m, x) => Math.abs(d) + m / 60 + x / 3600;
    lat = dms(nums[0], nums[1], nums[2]) * (/[Ss]/.test(s.split(/[EeWw]/)[0]) ? -1 : 1);
    lon = dms(nums[3], nums[4], nums[5]) * (/[Ww]/.test(s) || nums[3] < 0 ? -1 : 1);
  } else if (nums.length === 2) [lat, lon] = nums;
  else throw new Error("Enter coordinates as 'lat, lon', e.g. 34.0522, -118.2437");
  if (Math.abs(lat) > 100 && Math.abs(lon) < 40) { [lat, lon] = [lon, lat]; warn.push("Swapped latitude/longitude."); }
  if (lon > 100) { lon = -lon; warn.push("Assumed west longitude."); }
  return { lat, lon, warn };
}
const looksLikeCoords = (s) => /^[\s\-+0-9.,°'"NSEWnsewdms:]+$/.test(s) && (s.match(/\d+(\.\d+)?/g) || []).length >= 2;
async function locate() {
  const q = $("locInput").value.trim();
  $("locMatches").innerHTML = "";
  if (!q) return;
  const btn = $("btnLocate");
  busy(btn, true);
  try {
    if (looksLikeCoords(q)) { const c = parseCoords(q); await runSite(c.lat, c.lon, { label: c.warn.join(" ") || "Coordinates" }); return; }
    hint($("locStatus"), "Searching…");
    const url = "https://nominatim.openstreetmap.org/search?format=jsonv2&limit=5&countrycodes=us&viewbox=-119.0,34.9,-117.6,33.3&q=" + encodeURIComponent(q);
    const res = await (await fetch(url, { headers: { "Accept-Language": "en" } })).json();
    if (!res.length) { hint($("locStatus"), "No match. Try a simpler address, coordinates, or click the map.", true); return; }
    const matches = [];
    for (const r of res) {
      const m = { address: r.display_name, lat: +r.lat, lon: +r.lon };
      if (!matches.some((x) => x.address === m.address && haversineMi(x.lat, x.lon, m.lat, m.lon) < 0.1)) matches.push(m);
    }
    if (matches.length === 1) { pickMatch(matches[0]); return; }
    hint($("locStatus"), "Select a match:");
    for (const m of matches) {
      const b = document.createElement("button");
      const dup = matches.filter((x) => x.address === m.address).length > 1;
      b.type = "button"; b.textContent = m.address + (dup ? `  (${m.lat.toFixed(4)}, ${m.lon.toFixed(4)})` : "");
      b.onclick = () => pickMatch(m);
      $("locMatches").appendChild(b);
    }
  } catch (e) { hint($("locStatus"), e.message, true); }
  finally { busy(btn, false); }
}
function pickMatch(m) { $("locMatches").innerHTML = ""; runSite(m.lat, m.lon, { label: m.address.split(",").slice(0, 3).join(","), zoom: 14 }); }
$("btnLocate").onclick = locate;
$("locInput").addEventListener("keydown", (e) => { if (e.key === "Enter") locate(); });
// clear the site: pin, line and selection go; back to the county view of the latest storm
function clearSite() {
  state.reqId++;
  state.site = null; state.siteElev = null; state.sel = []; state.result = null; state.siteStorms = [];
  if (siteMarker) { siteMarker.remove(); siteMarker = null; }
  linkLayer.clearLayers();
  $("locInput").value = "";
  $("locMatches").innerHTML = "";
  hint($("locStatus"), "Search an address or lat, lon, use your location, or pick a gauge on the map.");
  $("btnClear").hidden = true;
  history.replaceState(null, "", location.pathname + location.search);
  map.setView([34.15, -118.3], 9, { animate: false });
  showLanding();
}
$("btnClear").onclick = clearSite;
$("btnLocateMe").onclick = () => {
  if (!navigator.geolocation) { hint($("locStatus"), "Location isn't available in this browser.", true); return; }
  const btn = $("btnLocateMe");
  busy(btn, true);
  navigator.geolocation.getCurrentPosition(
    (p) => { busy(btn, false); runSite(p.coords.latitude, p.coords.longitude, { label: "Your location", zoom: 14 }); },
    (err) => { busy(btn, false); hint($("locStatus"), "Couldn't get your location: " + err.message, true); },
    { enableHighAccuracy: true, timeout: 15000 });
};
// Deliberately no tap-to-move: the location only changes via search, "use my location", or a gauge popup.

// ------------------------------------------------------------------ the one step: site -> gauges -> storm -> analysis
function gaugeOk(g) {
  if (!g.last_record_utc) return false;
  const ref = g.last_pull_utc ? new Date(g.last_pull_utc) : new Date(state.status.data_as_of_utc);
  return (ref - new Date(g.last_record_utc)) / 3.6e6 <= CFG.staleH;
}
function siteWarnings(lat, lon, nearestMi) {
  const [a, b, c, d] = CFG.bbox, w = [];
  if (!(lat >= a && lat <= c && lon >= b && lon <= d) || nearestMi > 10)
    w.push("Site may be outside LA County. Only LA County DPW gauges are used; closer gauges operated by other agencies may exist.");
  if (nearestMi > CFG.farMi) w.push(`Nearest DPW gauge is ${nearestMi.toFixed(1)} mi away; rainfall at the site may differ substantially.`);
  return w;
}
async function runSite(lat, lon, opts = {}) {
  state.view = "site";
  // gauge: the site was picked by opening a gauge (no address); a shared link landing exactly on a gauge counts too
  const atGauge = opts.gauge || (state.gauges.find((g) => Math.abs(g.lat - lat) < 1e-4 && Math.abs(g.lon - lon) < 1e-4) || {}).id || null;
  state.site = { lat, lon, gauge: atGauge };
  state.siteElev = null;
  const token = ++state.reqId;
  if (!siteMarker) siteMarker = L.marker([lat, lon], { icon: siteIcon, interactive: false, title: "Project site", zIndexOffset: 1000 }).addTo(map);
  else siteMarker.setLatLng([lat, lon]);
  $("btnClear").hidden = false;
  hint($("locStatus"), `${opts.label ? opts.label + " · " : ""}${lat.toFixed(5)}, ${lon.toFixed(5)}`);
  $("results").innerHTML = `<p class="hint" style="font-size:14px">Finding the latest storm at this location…</p>`;
  setPeek(`<span class="peek-k">Analyzing</span><span class="peek-s">Finding the latest storm at this location…</span>`);
  if (opts.expand !== false) setSheet("full");          // a new location: show the details
  state.ranked = state.gauges.map((g) => ({ ...g, distance_mi: haversineMi(lat, lon, g.lat, g.lon), ok: gaugeOk(g) }))
    .sort((a, b) => a.distance_mi - b.distance_mi);
  const okIds = state.ranked.filter((g) => g.ok).map((g) => g.id);
  state.sel = opts.ids && opts.ids.length ? opts.ids.filter((id) => state.gmap[id]) : okIds.slice(0, CFG.nGauges);
  state.warnings = siteWarnings(lat, lon, state.ranked[0].distance_mi);
  drawLinks();
  fitToSelection(opts.zoom);
  await loadSiteStorms(opts.storm, token);
}
async function loadSiteStorms(wantStorm, token = state.reqId) {
  const gs = await getJSON(`gauge/${state.sel[0]}.json`).catch(() => ({ storms: [] }));
  if (token !== state.reqId) return;
  state.siteStorms = gs.storms || [];
  const sid = wantStorm || (state.siteStorms[0] && state.siteStorms[0].storm) || (state.storms[0] && state.storms[0].id);
  state.followLatest = !wantStorm || sid === (state.siteStorms[0] && state.siteStorms[0].storm);
  if (!sid) { $("results").innerHTML = note("info", "No storms recorded at the nearest gauge in the archive."); return; }
  await analyze(sid, { token });
}
function drawLinks() {
  linkLayer.clearLayers();
  if (!state.site || !state.sel.length) return;
  // one line: site → the gauge shown in the panel (the nearest, unless another was opened). Nearby gauges live in the panel's table.
  const g = state.gmap[state.sel[0]];
  L.polyline([[state.site.lat, state.site.lon], [g.lat, g.lon]], { color: C.accent, weight: 3, opacity: 0.95, interactive: false }).addTo(linkLayer);
}
function fitToSelection(zoom) {
  if (!state.site) return;
  const pts = [[state.site.lat, state.site.lon], ...state.sel.slice(0, 1).map((id) => [state.gmap[id].lat, state.gmap[id].lon])];
  // fit inside the part of the map not covered by the search card and the results panel/sheet
  const full = $("sheet").dataset.state === "full";
  const sideW = Math.min(660, window.innerWidth * 0.52);
  const pad = isDesktop()
    ? { paddingTopLeft: [40, 130], paddingBottomRight: [(full ? sideW : 420) + 40, 70] }
    : { paddingTopLeft: [30, 120], paddingBottomRight: [30, $("sheetHandle").offsetHeight + 80] };
  map.fitBounds(L.latLngBounds(pts).pad(0.2), { maxZoom: zoom || 14, animate: false, ...pad });
}
// detailed view of one gauge. From the map: always start over at that gauge (any site and its line are cleared), so
// you can jump around the county. From the nearby-gauges table (opts.compare): keep the site, show that gauge instead.
async function showGauge(id, opts = {}) {
  const g = state.gmap[id];
  if (!opts.compare || !state.site || state.site.gauge) return runSite(g.lat, g.lon, { label: `At ${shortName(g.name)}`, gauge: id });
  setSheet("full");
  if (state.sel[0] === id && state.result) return;
  const rest = state.sel.filter((x) => x !== id);
  state.sel = [id, ...rest].slice(0, Math.max(CFG.nGauges, state.sel.includes(id) ? state.sel.length : CFG.nGauges));
  drawLinks();
  const keep = state.stormId;
  const token = ++state.reqId;
  const gs = await getJSON(`gauge/${id}.json`).catch(() => ({ storms: [] }));
  if (token !== state.reqId) return;
  state.siteStorms = gs.storms || [];
  await analyze(keep, { token, silent: true });
}

// ------------------------------------------------------------------ analysis (assembled from pre-built files)
async function siteElevation() {
  if (state.siteElev != null || !state.site) return state.siteElev;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 3000);     // USGS can be slow: never hold up results
  try {
    const r = await (await fetch(`https://epqs.nationalmap.gov/v1/json?x=${state.site.lon}&y=${state.site.lat}&units=Feet&wkid=4326&includeDate=false`, { signal: ctl.signal })).json();
    const v = +r.value;
    state.siteElev = v > -1000 ? v : null;
  } catch { state.siteElev = null; }
  finally { clearTimeout(timer); }
  return state.siteElev;
}
async function analyze(sid, opts = {}) {
  const token = opts.token ?? ++state.reqId;
  const prev = state.result;
  try {
    const ids = state.sel;
    const [summary, siteElev, ...files] = await Promise.all([loadStorm(sid), siteElevation(),
      ...ids.map((id) => getJSON(`storm/${sid}/${id}.json`).catch(() => null))]);
    if (token !== state.reqId) return;
    const ranked = Object.fromEntries(state.ranked.map((g) => [g.id, g]));
    const gauges = ids.map((id, i) => {
      const meta = ranked[id] || state.gmap[id], f = files[i];
      const base = { id, name: meta.name, short: meta.short, distance_mi: meta.distance_mi, elev_ft: meta.elev_ft, bucket_in: meta.bucket_in };
      if (!f) return { ...base, error: "No record at this gauge for this storm." };
      const g = { ...f, ...base, flags: [...(f.flags || [])] };
      if (siteElev != null && g.elev_ft != null && Math.abs(siteElev - g.elev_ft) > CFG.elevDiffFt)
        g.flags.push({ level: "warn", msg: `Gauge elevation (${Math.round(g.elev_ft)} ft) differs from the site (${Math.round(siteElev)} ft) by more than ${CFG.elevDiffFt} ft.` });
      if (g.distance_mi > CFG.farMi) g.flags.push({ level: "warn", msg: `Gauge is ${g.distance_mi.toFixed(1)} mi from the site.` });
      return g;
    });
    const valid = gauges.filter((g) => g.durations && g.durations.length);
    valid.forEach((g) => {
      const others = valid.filter((o) => o !== g).map((o) => o.event_total_in).sort((a, b) => a - b);
      if (others.length < 2) return;
      const med = others.length % 2 ? others[(others.length - 1) / 2] : (others[others.length / 2 - 1] + others[others.length / 2]) / 2;
      if (med >= 0.2 && g.event_total_in < 0.3 * med) g.flags.push({ level: "warn", msg: `Storm total (${fmt(g.event_total_in)} in) is far below nearby gauges (median ${fmt(med)} in): possible clogged gauge or very localized rain.` });
      else if (med >= 0.1 && g.event_total_in > 3 * med) g.flags.push({ level: "warn", msg: `Storm total (${fmt(g.event_total_in)} in) is far above nearby gauges (median ${fmt(med)} in).` });
    });
    const p = valid[0];
    if (p) extremeCheck(p, valid.slice(1));
    const result = { storm: sid, event: { start: summary.start, end: summary.end, duration_h: summary.duration_h, ongoing: isLive(summary.end) },
      gauges, primary: p, site: { ...state.site, elev_ft: siteElev }, site_warnings: state.warnings || [], outages: summary.outages || [],
      disclaimer: state.status.disclaimer, noaa_version: (p && p.pfds && p.pfds.version) || state.status.noaa_version,
      analyzed_at: state.status.data_as_of_utc };
    renderResults(result, prev);
    writePermalink();
  } catch (e) { if (token === state.reqId) $("results").innerHTML = note("error", e.message); }
}
function extremeCheck(p, others) {
  const worst = p.durations.reduce((a, b) => ((b.ri.value || 0) > (a.ri.value || 0) ? b : a), p.durations[0]);
  if (!worst || !(worst.ri.value >= 100)) return;
  const peers = others.map((g) => g.durations.find((x) => x.duration === worst.duration)).filter(Boolean);
  const strong = peers.filter((x) => (x.ri.value || 0) >= 25).length;
  const verdict = !peers.length ? "No nearby gauge to corroborate it."
    : strong ? `Corroborated: ${strong} of ${peers.length} nearby gauges also exceeded 25-yr.`
    : `Not corroborated by ${peers.length} nearby gauge${peers.length > 1 ? "s" : ""}; check the raw record.`;
  p.flags.unshift({ level: "warn", msg: `Extreme ${disp(worst)} depth (${fmt(worst.depth_in)} in, ${riText(rankOf(worst.ri))}). ${verdict} Verify before citing.` });
}

// ------------------------------------------------------------------ permalinks, download, refresh
function writePermalink() {
  if (state.view === "stream" && state.streamId && state.stormId) { history.replaceState(null, "", `#stream=${state.streamId}&storm=${state.stormId}`); return; }
  if (!state.site || !state.stormId) return;
  history.replaceState(null, "", `#site=${state.site.lat.toFixed(5)},${state.site.lon.toFixed(5)}&storm=${state.stormId}&g=${state.sel.join(",")}`);
}
async function applyPermalink() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get("stream") && state.smap[h.get("stream")] && state.storms.length) {
    const found = state.storms.some((s) => s.id === h.get("storm"));
    await loadStorm(found ? h.get("storm") : state.storms[0].id);
    await showStream(h.get("stream"));
    if (h.get("storm") && !found) hint($("locStatus"), "That link's storm is no longer in the archive (storms can merge as data arrives); showing the latest storm.", true);
    return true;
  }
  if (!h.get("site")) return false;
  const [lat, lon] = h.get("site").split(",").map(Number);
  if (!isFinite(lat) || !isFinite(lon)) return false;
  await runSite(lat, lon, { label: "Shared link", storm: h.get("storm") || null, ids: (h.get("g") || "").split(",").filter(Boolean) });
  return true;
}
const linkIcon = `<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M8.5 11.5a3 3 0 0 0 4.2 0l2.6-2.6a3 3 0 0 0-4.2-4.2L10 5.8M11.5 8.5a3 3 0 0 0-4.2 0L4.7 11.1a3 3 0 0 0 4.2 4.2l1.1-1.1" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>`;
async function copyLink(btn) {
  writePermalink();
  try { await navigator.clipboard.writeText(location.href); btn.textContent = "Link copied"; }
  catch { prompt("Copy this link:", location.href); }
  setTimeout(() => (btn.innerHTML = linkIcon + "Copy link"), 1800);
}
function downloadData() {
  const d = state.result;
  if (!d) return;
  const out = { generated: new Date().toISOString(), source: REPO, permalink: location.href, ...d };
  delete out.primary;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 2)], { type: "application/json" }));
  a.download = `storm-${d.storm}-${d.site.lat.toFixed(4)}_${d.site.lon.toFixed(4)}.json`;
  a.click();
  URL.revokeObjectURL(a.href);
}
// live updates: check for a newer archive build; refresh results + map in place
async function poll(force = false) {
  try {
    const s = await (await fetch(API + "status.json", { cache: "no-store" })).json();
    if (!force && state.status && s.data_as_of_utc === state.status.data_as_of_utc) { renderStatus(); return false; }
    cache.clear();
    const [gauges, storms] = await Promise.all([getJSON("gauges.json"), getJSON("storms.json")]);
    state.status = s; state.storms = storms; state.gauges = gauges;
    gauges.forEach((g) => (state.gmap[g.id] = g));
    renderStatus();
    if (state.view !== "stream") await refreshStreams();
    if (state.view === "landing") await showLanding();
    else if (state.view === "forecast") {                     // keep the map and "This storm" current behind the forecast
      const sid = state.storms.some((x) => x.id === state.stormId) ? state.stormId : state.storms[0] && state.storms[0].id;
      if (sid) await loadStorm(sid);
      if (fc.tab === "storm" && !fc.open) await renderForecast();
    }
    else if (state.view === "stream") {
      await refreshStreams();
      const sid = state.storms.some((x) => x.id === state.stormId) ? state.stormId : state.storms[0] && state.storms[0].id;
      if (sid) { await loadStorm(sid); await showStream(state.streamId, { silent: true, expand: false }); }
    }
    else if (state.site) {
      const gs = await getJSON(`gauge/${state.sel[0]}.json`).catch(() => ({ storms: [] }));
      state.siteStorms = gs.storms || [];
      // stay on the most recent storm if that's what the user is watching (a new storm may have started)
      const sid = state.followLatest && state.siteStorms[0] ? state.siteStorms[0].storm : state.stormId;
      await analyze(sid, { silent: true });
    }
    return true;
  } catch { return false; }
}

// ------------------------------------------------------------------ results rendering
function rangeText(d, key, unit = " in", digits = 2) {
  const a = d[key], b = d[key + "_excl"];
  if (d.has_range && b != null && Math.abs(a - b) > 1e-6) return `${fmt(Math.min(a, b), digits)}–${fmt(Math.max(a, b), digits)}${unit}`;
  return `${fmt(a, digits)}${unit}`;
}
// one value + its AEP (the best estimate: delayed data spread over its gap); the range is kept only in the Details tables
function riCell(d) { if (!d || !d.ri) return "–"; const r = rankOf(d.ri); return `${esc(riText(r))} <span class="aep">${esc(aepText(r))}</span>`; }
function riRangeDetail(d) {
  if (!d || !d.ri) return "–";
  const a = rankOf(d.ri), b = d.has_range && d.ri_excl ? rankOf(d.ri_excl) : a;
  return riText(Math.min(a, b)) === riText(Math.max(a, b)) ? riText(a) : `${riText(Math.min(a, b))} to ${riText(Math.max(a, b))}`;
}
function riMeter(d) {
  if (!d || !d.ri) return "";
  const r = rankOf(d.ri);
  return `<div class="meter" role="img" aria-label="Return period ${esc(riText(r))} on a 1 to 1,000-year scale">${rampHTML(r)}</div>`;
}
function headlineText(w) { return headlineFor(rankOf(w.ri), ""); }
const durWords = (d) => (d === "1-hr" ? "1 hour" : d.replace("-hr", " hours"));
function depthMeter(x) {
  const f = Math.min(1, x.depth_in / depthMax(disp(x)));
  return `<div class="meter" role="img" aria-label="${fmt(x.depth_in)} inches">${scaleHTML([], "", f, colorAt(f))}</div>`;
}
function riBig(r) { return r < 0 ? "–" : r < 1 ? "&lt;1<small>yr</small>" : r >= 1000 ? "&gt;1,000<small>yr</small>" : `≈ ${niceT(r)}<small>yr</small>`; }
// one quiet source line for the bottom of the panel (the full disclaimer is in the README and the downloaded data)
function footLine(asOf) {
  return `<footer class="foot">LA County DPW gauge telemetry (provisional) · NOAA Atlas 14 Vol. 6, partial-duration${asOf ? ` · data as of ${esc(tlabel(asOf))}` : ""} · <a href="${REPO}" target="_blank" rel="noopener">Source &amp; method</a></footer>`;
}
function secHead(n, title, dek) { return `<div class="sec-head">${n ? `<span class="n">${n}</span>` : ""}<h3>${esc(title)}</h3></div>${dek ? `<p class="dek">${dek}</p>` : ""}`; }
function stormMenuHTML(d) {
  const items = state.siteStorms.length ? state.siteStorms : [];
  return `<div class="storm-menu"><button class="storm-btn" id="stormBtn" type="button" aria-haspopup="listbox" aria-expanded="false">
      ${esc(evRange(d.event.start, d.event.end))}${d.event.ongoing ? ' <span class="chip warn">Ongoing</span>' : ""}
      <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5.5 8l4.5 4.5L14.5 8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
    <div class="menu hidden" id="stormList" role="listbox">${items.map((ev, i) => {
      const p = dparts(ev.start);
      return `<div class="row e-row${ev.storm === d.storm ? " sel" : ""}" role="option" data-s="${esc(ev.storm)}" tabindex="0">
        <div class="e-date"><div class="d">${p.day}</div><div class="m">${p.mon}</div></div>
        <div class="e-main"><div class="depth">${fmt(ev.depth_in)} in<small>${fmt(ev.duration_h, 1)} h${i === 0 ? '<span class="now-tag">latest</span>' : ""}</small></div></div>
        ${ev.worst ? riBadge(ev.worst.rank) : "<span></span>"}</div>`;
    }).join("") || '<p class="hint" style="padding:8px">No other storms at this gauge.</p>'}</div></div>`;
}
function bindBar() {
  $("btnNewSearch").onclick = () => { setSheet("peek"); setTimeout(() => { $("locInput").select(); $("locInput").focus(); }, 340); };
  $("btnCopy").onclick = (e) => copyLink(e.currentTarget);
  $("btnDownload").onclick = downloadData;
  $("btnRefresh").onclick = async (e) => {
    const b = e.currentTarget; busy(b, true);
    const changed = await poll(true);
    busy(b, false);
    if (!changed) b.title = "Already up to date";
  };
  const btn = $("stormBtn"), list = $("stormList");
  btn.onclick = (e) => { e.stopPropagation(); const open = list.classList.toggle("hidden") === false; btn.setAttribute("aria-expanded", open); };
  list.querySelectorAll("[data-s]").forEach((el) => {
    const go = () => { list.classList.add("hidden"); state.followLatest = el.dataset.s === (state.siteStorms[0] && state.siteStorms[0].storm); analyze(el.dataset.s); };
    el.onclick = go;
    el.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } };
  });
}

// close the storm menu on any outside click or Escape (one global listener)
document.addEventListener("click", (e) => {
  const list = $("stormList");
  if (list && !e.target.closest(".storm-menu")) { list.classList.add("hidden"); $("stormBtn")?.setAttribute("aria-expanded", "false"); }
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("stormList")?.classList.add("hidden"); });

function renderResults(d, prev) {
  state.result = d;
  styleStreams();
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  const p = d.primary;
  let html = `<div class="bar">
    ${stormMenuHTML(d)}<span class="grow"></span>
    <button class="btn btn-sm" id="btnNewSearch" type="button" title="Search another location">New search</button>
    <button class="btn btn-sm" id="btnRefresh" type="button" title="Check for newer data">Refresh</button>
    <button class="btn btn-sm" id="btnCopy" type="button">${linkIcon}Copy link</button>
    <button class="btn btn-sm" id="btnDownload" type="button" title="Download this analysis as JSON">Download data</button>
  </div>`;
  if (d.event.ongoing) html += `<div class="banner"><b>Storm may still be in progress</b> · results are provisional and update automatically.</div>`;
  if (!p) {
    html += `<div class="notes-box">${note("error", "No selected gauge has data for this storm.")}${d.gauges.filter((g) => g.error).map((g) => note("warn", `${shortName(g.name)}: ${g.error}`)).join("")}</div>`;
    $("results").innerHTML = html;
    bindBar();
    return;
  }
  const w = p.worst, wd = p.durations.find((x) => x.duration === w.duration);
  const wr = rankOf(w.ri), dm = depthMode();
  const d1 = p.durations.find((x) => disp(x) === "1-hr");
  const where = `${shortName(p.name)}, ${fmt(p.distance_mi, 1)} mi from site`, when = dateRange(d.event.start, d.event.end);
  const riAep = (r) => `${riText(r)}${r >= 1 && r < 1000 ? ` (${aepText(r)})` : ""}`;
  let head, fact, figs;
  if (!dm) {          // recurrence: the rarest duration leads
    head = headlineText(w);
    fact = [wr >= 1 ? aepText(wr) : "No duration reached NOAA's 1-year depth", `${disp(w)} rain at ${where}`, when];
    figs = [["Storm total", `${fmt(p.event_total_in)} in`], ["Peak 1-hr intensity", `${fmt(d1 && d1.intensity_inhr)} in/hr`]];
  } else {            // depth: the map's duration (or the storm total) leads
    const sel = state.dur === "Total" ? null : p.durations.find((x) => disp(x) === state.dur);
    head = sel ? `<em>${fmt(sel.depth_in)} in</em> in ${durWords(state.dur)}` : `<em>${fmt(p.event_total_in)} in</em> storm total`;
    fact = [sel ? riAep(rankOf(sel.ri)) : `Rarest: ${disp(w)}, ${riAep(wr)}`, where, when];
    figs = [...(sel ? [["Storm total", `${fmt(p.event_total_in)} in`]] : []), ["Peak 1-hr intensity", `${fmt(d1 && d1.intensity_inhr)} in/hr`]];
  }
  setPeek(`<span class="peek-k">${d.event.ongoing ? "Storm in progress" : "Latest storm"}</span><span class="peek-h">${head}${!dm && wr >= 1 && wr < 1000 ? ` <span class="peek-aep">${esc(aepText(wr))}</span>` : ""}</span><span class="peek-s">${esc(shortName(p.name))} · ${esc(when)}</span>`);
  html += `<div class="hero fade-in"><div>
      <h1 id="hHead">${head}</h1><p class="aep-line">${esc(fact.join(" · "))}</p>
      <div class="keyfigs">${figs.map(([k, v]) => `<div><span>${k}</span><b>${v}</b></div>`).join("")}</div>
    </div></div>
    <div class="stats fade-in">${p.durations.map((x) => {
      const r = rankOf(x.ri);
      return `<div class="stat" data-k="${esc(x.duration)}"><div class="kicker">Max ${esc(disp(x))}</div>` + (dm
        ? `<div class="v">${fmt(x.depth_in)}<small>in</small></div><div class="ri">${esc(riText(r))}</div><div class="aep">${esc(aepText(r))}</div>${depthMeter(x)}`
        : `<div class="v">${riBig(r)}</div><div class="ri">${esc(aepText(r)) || "&nbsp;"}</div><div class="aep">${fmt(x.depth_in)} in</div>${riMeter(x)}`) + `</div>`;
    }).join("")}</div>`;
  html += `<section class="sec">${secHead("", "Rainfall over time")}
    <div class="charts">
      <div class="fig"><h4>15-minute rainfall (in)</h4><div class="canvaswrap"><canvas id="cHyeto"></canvas></div>
        ${(p.hyetograph || []).some((b) => b.lump) ? `<div class="key"><span><i style="background:${C.accent}"></i>Rainfall</span><span><i style="background:${C.lump}"></i>Delayed data</span></div>` : ""}</div>
      <div class="fig"><h4>Cumulative rainfall (in)</h4><div class="canvaswrap"><canvas id="cMass"></canvas></div></div>
    </div></section>`;
  html += `<section class="sec">${secHead("", "Compared with NOAA Atlas 14")}
    <div class="fig"><div class="canvaswrap tall"><canvas id="cDDF"></canvas></div><div class="key"><span><i style="background:${C.ink};border-radius:50%"></i>This storm</span><span><i style="background:linear-gradient(90deg,${C.ramp[0]},${C.ramp[6]})"></i>NOAA 1 → 100-yr</span></div></div></section>`;
  html += comparisonTable(d);
  // data quality: only real warnings; no section at all when the record is clean
  const lvl = { error: 0, warn: 1 };
  const notes = [...p.flags.filter((f) => f.level in lvl).sort((a, b) => lvl[a.level] - lvl[b.level]).map((f) => note(f.level, f.msg)),
    ...d.site_warnings.map((m) => note("warn", m))];
  if (notes.length) html += `<section class="sec">${secHead("", "Data quality")}<div class="notes-box">${notes.join("")}</div></section>`;
  html += `<section class="sec">${secHead("", "Details")}`;
  d.gauges.forEach((g) => (html += gaugeDetail(g, false)));
  html += `</section>${footLine(d.analyzed_at)}`;
  const body = $("sheetBody"), scroll = body.scrollTop;
  $("results").innerHTML = html;
  body.scrollTop = prev && prev.storm === d.storm ? scroll : 0;   // keep place on live updates; top for a new storm
  bindBar();
  drawCharts(p);
  // live update: briefly highlight numbers that changed since the last render of the same storm
  if (prev && prev.storm === d.storm && prev.primary && prev.primary.id === p.id) {
    p.durations.forEach((x) => {
      const o = prev.primary.durations.find((y) => y.duration === x.duration);
      if (o && Math.abs(o.depth_in - x.depth_in) > 1e-6) document.querySelector(`.stat[data-k="${x.duration}"]`)?.classList.add("flash");
    });
  }
}
function comparisonTable(d) {
  const gs = d.gauges;
  const dm = depthMode();
  let t = `<section class="sec">${secHead("", dm ? "Nearby gauges · max depth (in)" : "Nearby gauges · recurrence interval")}<div class="tablewrap"><table><thead><tr><th>Duration</th>`;
  gs.forEach((g, i) => (t += `<th class="gauge-th ${i === 0 ? "primary" : ""}">${i === 0 ? `<span class="shown">Shown above</span>${esc(shortName(g.short || g.name))}` : `<button type="button" class="gauge-link" data-view="${esc(g.id)}">${esc(shortName(g.short || g.name))}</button>`}<span class="sub">${fmt(g.distance_mi, 1)} mi${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}</span></th>`));
  t += `</tr></thead><tbody>`;
  const ref = gs.find((g) => g.durations && g.durations.length);
  if (ref) ref.durations.forEach((_, k) => {
    t += `<tr><td class="strong">${esc(disp(ref.durations[k]))}</td>`;
    gs.forEach((g, i) => {
      const x = g.durations && g.durations[k];
      t += x ? `<td class="${x.touches_lump ? "flagged" : ""}${i === 0 ? " strong" : ""}"${x.touches_lump ? ' title="Includes delayed data; see Details for the range"' : ""}>${dm ? `${fmt(x.depth_in)}<span class="sub">${riCell(x)}</span>` : `${esc(riText(rankOf(x.ri)))}<span class="sub">${fmt(x.depth_in)} in · ${esc(aepText(rankOf(x.ri)))}</span>`}</td>` : `<td>–</td>`;
    });
    t += `</tr>`;
  });
  t += `<tr><td class="strong">Storm total</td>${gs.map((g, i) => `<td class="${i === 0 ? "strong" : ""}">${g.durations ? fmt(g.event_total_in) : "–"}</td>`).join("")}</tr></tbody></table></div></section>`;
  setTimeout(() => document.querySelectorAll(".gauge-link[data-view]").forEach((b) => (b.onclick = () => showGauge(b.dataset.view, { compare: true }))), 0);
  return t;
}
function gaugeDetail(g, open) {
  const meta = `${fmt(g.distance_mi, 1)} mi${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}${g.bucket_in ? ` · ${g.bucket_in > 0.02 ? "1 mm" : "0.01 in"} bucket` : ""} · ID ${esc(g.id)}`;
  let s = `<details class="fold" ${open ? "open" : ""}><summary><span class="t">${esc(shortName(g.name))}</span><span class="m">${meta}</span></summary><div class="body">`;
  if (g.error) return s + note("error", g.error) + `</div></details>`;
  if (!open && (g.flags || []).length) s += `<div class="notes-box">${g.flags.map((f) => note(f.level, f.msg)).join("")}</div>`;
  if (g.durations && g.durations.length) {
    s += `<div class="tablewrap"><table><thead><tr><th>Duration</th><th>Max depth (in)</th><th>Intensity (in/hr)</th><th>Return period</th><th>AEP</th><th>Window (Pacific)</th><th>Notes</th></tr></thead><tbody>`;
    g.durations.forEach((x) => {
      const n = [x.touches_lump && "delayed data (range)", x.touches_gap && "missing telemetry", x.incomplete && "record incomplete"].filter(Boolean).join(", ");
      s += `<tr><td class="strong">${esc(disp(x))}</td><td class="${x.touches_lump ? "flagged" : ""}">${rangeText(x, "depth_in", "", 3)}</td><td>${fmt(x.intensity_inhr)}</td><td>${esc(riRangeDetail(x))}</td><td>${esc(aepText(rankOf(x.ri)))}</td><td>${x.depth_in > 0 ? `${esc(tlabel(x.window_start))} – ${esc(tlabel(x.window_end))}` : "–"}</td><td>${esc(n)}</td></tr>`;
    });
    s += `</tbody></table></div>`;
  }
  if (g.pfds) {
    const p = g.pfds, rows = [["1-hr", "60-min"], ["6-hr", "6-hr"], ["12-hr", "12-hr"], ["24-hr", "24-hr"], ["48-hr", "2-day"]];
    s += `<div class="sublabel"><span class="kicker">NOAA Atlas 14 at this gauge · depth (in)</span><span class="kicker">${esc(p.series)}</span></div><div class="tablewrap"><table><thead><tr><th>Duration</th>${p.aris.map((a) => `<th>${a}-yr</th>`).join("")}</tr></thead><tbody>`;
    rows.forEach(([lab, k]) => { const r = p.depth_in[k]; if (r) s += `<tr><td class="strong">${lab}</td>${r.map((v) => `<td>${fmt(v)}</td>`).join("")}</tr>`; });
    s += `</tbody></table></div>`;
  }
  return s + `</div></details>`;
}

// ------------------------------------------------------------------ charts
function baseOpts() {
  Chart.defaults.font.family = "Inter, system-ui, sans-serif";
  Chart.defaults.font.size = 11;
  Chart.defaults.color = C.muted;
  return { maintainAspectRatio: false, animation: { duration: 400, easing: "easeOutQuart" }, interaction: { mode: "index", intersect: false },
    plugins: { legend: { display: false }, tooltip: { backgroundColor: C.ink, padding: 10, cornerRadius: 8, displayColors: false, titleFont: { weight: "600" }, bodyFont: { size: 12 } } },
    scales: { x: { grid: { display: false }, border: { color: C.ink }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 5 } },
              y: { grid: { color: C.rule }, border: { display: false }, beginAtZero: true, ticks: { maxTicksLimit: 5 } } } };
}
const endLabels = {
  id: "endLabels",
  afterDatasetsDraw(chart) {
    const { ctx } = chart, items = [];
    ctx.save();
    ctx.font = "600 11px Inter, system-ui, sans-serif";
    ctx.textBaseline = "middle";
    chart.data.datasets.forEach((ds, i) => {
      if (!ds.endLabel || !chart.isDatasetVisible(i)) return;
      const meta = chart.getDatasetMeta(i), pt = meta.data[meta.data.length - 1];
      if (pt) items.push({ text: ds.endLabel, color: ds.borderColor, x: pt.x + 8, y: pt.y });
    });
    items.sort((a, b) => a.y - b.y);
    for (let k = 1; k < items.length; k++) items[k].y = Math.max(items[k].y, items[k - 1].y + 12);
    items.forEach((it) => { ctx.fillStyle = it.color; ctx.fillText(it.text, it.x, it.y); });
    ctx.restore();
  },
};
function drawCharts(g) {
  const hy = g.hyetograph || [];
  let lastDay = "";
  const labels = hy.map((b) => { const day = dparts(b.t).key; const s = day !== lastDay ? tlabel(b.t) : tlabel(b.t, false); lastDay = day; return s; });
  const o1 = baseOpts();
  o1.plugins.tooltip.callbacks = { title: (c) => tlabel(hy[c[0].dataIndex].t), label: (c) => `${c.parsed.y.toFixed(3)} in${hy[c.dataIndex].lump ? " · delayed data" : ""}` };
  state.charts.push(new Chart($("cHyeto"), { type: "bar", data: { labels, datasets: [{ data: hy.map((b) => b.depth_in),
    backgroundColor: hy.map((b) => (b.lump ? C.lump : C.accent)), hoverBackgroundColor: C.accentDeep, borderRadius: { topLeft: 2, topRight: 2 },
    borderSkipped: "bottom", categoryPercentage: 0.95, barPercentage: 0.85 }] }, options: o1 }));
  const o2 = baseOpts();
  o2.plugins.tooltip.callbacks = { title: (c) => tlabel(hy[c[0].dataIndex].t), label: (c) => `${c.parsed.y.toFixed(2)} in` };
  const ctx2 = $("cMass").getContext("2d"), grad = ctx2.createLinearGradient(0, 0, 0, 240);
  grad.addColorStop(0, "rgba(37,106,191,0.22)"); grad.addColorStop(1, "rgba(37,106,191,0)");
  state.charts.push(new Chart(ctx2, { type: "line", data: { labels, datasets: [{ data: hy.map((b) => b.cum_in),
    borderColor: C.accent, borderWidth: 2.25, pointRadius: 0, pointHoverRadius: 4, tension: 0.15, fill: true, backgroundColor: grad }] }, options: o2 }));
  const p = g.pfds;
  if (!p) return;
  const keys = [["60-min", 1], ["6-hr", 6], ["12-hr", 12], ["24-hr", 24], ["2-day", 48]];
  const ds = [1, 2, 5, 10, 25, 50, 100].map((T, i) => ({ type: "line", label: `${T}-yr`, endLabel: `${T}-yr`, borderColor: C.ramp[i], borderWidth: T === 100 || T === 10 ? 2 : 1.4,
    pointRadius: 0, pointHitRadius: 6, tension: 0.25,
    data: keys.filter(([k]) => p.depth_in[k]).map(([k, h]) => ({ x: h, y: p.depth_in[k][p.aris.indexOf(T)] })) }));
  ds.push({ type: "line", label: "This storm", showLine: true, borderColor: "rgba(11,18,32,.25)", borderDash: [3, 4], borderWidth: 1,
    data: g.durations.map((x) => ({ x: x.minutes / 60, y: Math.max(x.depth_in, 0.005), lump: x.touches_lump, ri: `${riText(rankOf(x.ri))} (${aepText(rankOf(x.ri))})` })),
    pointRadius: 6, pointHoverRadius: 8, pointBackgroundColor: C.ink, pointBorderColor: "#ffffff", pointBorderWidth: 2.5 });
  const o3 = baseOpts();
  o3.layout = { padding: { right: 46, top: 8 } };
  o3.interaction = { mode: "nearest", intersect: false };
  const fh = (h) => `${h}-hr`;
  o3.plugins.tooltip.callbacks = { title: () => "", label: (c) => c.dataset.label === "This storm"
    ? `This storm · ${fh(c.raw.x)}: ${c.raw.y.toFixed(2)} in → ${c.raw.ri}${c.raw.lump ? " · includes delayed data" : ""}` : `NOAA ${c.dataset.label} · ${fh(c.raw.x)}: ${c.raw.y.toFixed(2)} in` };
  o3.scales.x = { type: "logarithmic", min: 0.8, max: 60, grid: { color: C.rule }, border: { color: C.ink }, title: { display: true, text: "Duration", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [1, 6, 12, 24, 48].map((v) => ({ value: v })); }, ticks: { autoSkip: false, maxRotation: 0, callback: (v) => fh(v) } };
  o3.scales.y = { type: "logarithmic", grid: { color: C.rule }, border: { display: false }, title: { display: true, text: "Depth (in)", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20].filter((v) => v >= ax.min && v <= ax.max).map((v) => ({ value: v })); },
    ticks: { autoSkip: false, callback: (v) => String(v) } };
  state.charts.push(new Chart($("cDDF"), { data: { datasets: ds }, options: o3, plugins: [endLabels] }));
}

// ------------------------------------------------------------------ bottom sheet: minimised headline strip <-> full screen
function setPeek(html) { $("peek").innerHTML = html; placeToggle(); }
// float the Recurrence / Depth pill at the top center of the visible map; if the search and results cards leave
// too little room, use short labels, then tuck it just below them. Phones position it in CSS (above the legend).
function placeToggle() {
  const el = $("metricSeg");
  if (!el) return;
  if (!isDesktop()) { el.style.left = el.style.top = ""; el.classList.remove("short"); return; }
  const pane = $("mainpane").getBoundingClientRect(), sh = $("sheet"), sr = sh.getBoundingClientRect();
  const full = sh.dataset.state === "full", sc = document.querySelector(".searchcard").getBoundingClientRect();
  const mapW = full ? sr.left - pane.left : pane.width;
  const lo = sc.right - pane.left + 12, hi = (full ? mapW : sr.left - pane.left) - 12;
  for (const short of [false, true]) {
    el.classList.toggle("short", short);
    const w = el.offsetWidth, mid = (mapW - w) / 2;
    if (mid >= lo && mid + w <= hi) { el.style.left = `${mid}px`; el.style.top = "14px"; return; }
    if (hi - lo >= w) { el.style.left = `${lo + (hi - lo - w) / 2}px`; el.style.top = "14px"; return; }
  }
  const below = Math.max(sc.bottom, full ? 0 : sr.bottom) - pane.top + 10;
  el.style.left = `${Math.max(14, (mapW - el.offsetWidth) / 2)}px`;
  el.style.top = `${below}px`;
}
function setSheet(s) {
  const sheet = $("sheet");
  sheet.dataset.state = s;
  sheet.style.top = "";
  $("sheetHandle").setAttribute("aria-expanded", String(s === "full"));
  $("sheetBody").inert = s !== "full";
  document.body.classList.toggle("panel-open", s === "full");
  if (state.view === "forecast") markForecastSeen();
  placeToggle();
  setTimeout(placeToggle, 340);   // again once the panel's width transition has finished
}
const toggleSheet = () => setSheet($("sheet").dataset.state === "full" ? "peek" : "full");
(function initSheet() {
  const sheet = $("sheet"), handle = $("sheetHandle"), pane = $("mainpane");
  let drag = null;
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== undefined && e.button !== 0) return;
    drag = { y: e.clientY, top: sheet.offsetTop, t: performance.now(), moved: false, last: e.clientY };
    handle.setPointerCapture(e.pointerId);
  });
  handle.addEventListener("pointermove", (e) => {
    if (!drag || isDesktop()) return;                      // desktop side panel: click to open/close only
    const dy = e.clientY - drag.y;
    if (!drag.moved && Math.abs(dy) < 5) return;          // a tap, not a drag
    drag.moved = true;
    sheet.classList.add("dragging");
    const max = pane.clientHeight - handle.offsetHeight;
    sheet.style.top = Math.max(0, Math.min(max, drag.top + dy)) + "px";
    drag.v = (e.clientY - drag.last) / Math.max(1, performance.now() - (drag.lt || drag.t));
    drag.last = e.clientY; drag.lt = performance.now();
  });
  const end = (e) => {
    if (!drag) return;
    sheet.classList.remove("dragging");
    if (!drag.moved) toggleSheet();
    else {
      const max = pane.clientHeight - handle.offsetHeight, top = sheet.offsetTop, v = drag.v || 0;
      // snap by flick direction, otherwise by which half the sheet ended in
      setSheet(v < -0.4 ? "full" : v > 0.4 ? "peek" : top < max / 2 ? "full" : "peek");
    }
    drag = null;
  };
  handle.addEventListener("pointerup", end);
  handle.addEventListener("pointercancel", end);
  handle.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleSheet(); } });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && sheet.dataset.state === "full" && !document.querySelector(".menu:not(.hidden)")) setSheet("peek");
  });
  setSheet("peek");
  window.addEventListener("resize", () => { placeControls(); placeToggle(); map.invalidateSize({ pan: false }); });
})();


boot();

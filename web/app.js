/* StormEvents (static / GitHub Pages) — reads pre-built data from ./api/, no server needed. */
"use strict";

// Self-heal after a deploy: GitHub Pages lets browsers cache index.html (~10 min) while serving the newest
// app.js. If this script finds an outdated page around it, reload once so the browser revalidates the page.
(function ensureFreshPage() {
  if (document.getElementById("splitter")) { try { sessionStorage.removeItem("se:reloaded"); } catch { /* ignore */ } return; }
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

const C = {
  accent: "#256abf", accentDeep: "#17488a", ink: "#0b1220", ink2: "#434c5b", muted: "#8a93a1", rule: "#e8eaee", lump: "#b8c2ce",
  ramp: ["#a9cbf3", "#7eb0ec", "#4f92e2", "#2f78d0", "#225fae", "#1a4b8c", "#0f3365"],
};
const CFG = { nGauges: 4, farMi: 4, elevDiffFt: 1000, bbox: [33.28, -118.96, 34.83, -117.64], staleH: 3 };
const state = { site: null, siteInfo: null, event: null, markers: {}, gauges: [], gmap: {}, status: null, charts: [],
  result: null, stormMode: false, siteElev: null };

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
function busy(btn, on) { btn.classList.toggle("busy", on); btn.disabled = on; }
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
const TZ = "America/Los_Angeles";
function tlabel(iso, withDate = true) {
  return new Date(iso).toLocaleString("en-US", { timeZone: TZ, ...(withDate ? { month: "short", day: "numeric" } : {}), hour: "numeric", minute: "2-digit" });
}
function dparts(iso) {
  const d = new Date(iso);
  return { day: d.toLocaleString("en-US", { timeZone: TZ, day: "numeric" }), mon: d.toLocaleString("en-US", { timeZone: TZ, month: "short" }),
    key: d.toLocaleDateString("en-US", { timeZone: TZ }) };
}
function evRange(a, b) { return `${tlabel(a)} → ${dparts(a).key === dparts(b).key ? tlabel(b, false) : tlabel(b)}`; }
function niceT(t) { return t < 10 ? (Math.round(t * 10) / 10).toString() : Math.round(t).toString(); }
function badgeClass(rank) { return rank >= 50 ? "b3" : rank >= 10 ? "b2" : rank >= 1 ? "b1" : ""; }
function haversineMi(a, b, c, d) {
  const R = 3958.8, r = Math.PI / 180, dp = (c - a) * r, dl = (d - b) * r;
  const h = Math.sin(dp / 2) ** 2 + Math.cos(a * r) * Math.cos(c * r) * Math.sin(dl / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
}

// ------------------------------------------------------------------ map
const map = L.map("map", { zoomControl: false }).setView([34.15, -118.3], 9);
L.control.zoom({ position: "topright" }).addTo(map);
const usgs = L.tileLayer("https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
  { maxZoom: 20, maxNativeZoom: 16, attribution: "Imagery: USGS The National Map" });
const lariac = L.tileLayer("https://cache.gis.lacounty.gov/cache/rest/services/LACounty_Cache/LACounty_Aerial/MapServer/tile/{z}/{y}/{x}",
  { maxZoom: 21, maxNativeZoom: 20, attribution: "Imagery: LA County LARIAC" });
usgs.addTo(map);
const layerControl = L.control.layers({ "USGS imagery": usgs, "LA County aerial (LARIAC)": lariac }, null, { position: "topright" }).addTo(map);
L.control.scale({ imperial: true, metric: false, position: "bottomleft" }).addTo(map);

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
    const labels = L.maplibreGL({ style, pane: "labels", interactive: false,
      attribution: '<a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a> © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>' });
    labels.addTo(map);
    layerControl.addOverlay(labels, "Labels");
  } catch (e) { console.warn("Labels unavailable:", e); }
})();

let siteMarker = null;
const linkLayer = L.layerGroup().addTo(map);
const siteIcon = L.divIcon({ className: "", html: '<div class="site-pin"></div>', iconSize: [20, 20], iconAnchor: [10, 10] });
const MARKER = {
  base: { radius: 4.5, color: "#ffffff", weight: 1.5, fillColor: "#0b1220", fillOpacity: 0.55 },
  compare: { radius: 6.5, color: "#ffffff", weight: 2, fillColor: C.accent, fillOpacity: 1 },
  primary: { radius: 9, color: "#ffffff", weight: 3, fillColor: C.accent, fillOpacity: 1 },
};
function styleMarkers() {
  const chosen = state.siteInfo ? selectedGaugeIds() : [];
  const primary = chosen[0];
  for (const [id, m] of Object.entries(state.markers)) {
    if (state.stormMode && m._storm) {
      m.setStyle({ radius: id === primary ? 9 : 6.5, color: chosen.includes(id) ? C.ink : "#ffffff", weight: id === primary ? 3 : 1.5, fillColor: m._storm, fillOpacity: 1 });
    } else m.setStyle(id === primary ? MARKER.primary : chosen.includes(id) ? MARKER.compare : MARKER.base);
    if (chosen.includes(id)) m.bringToFront();
  }
}
function gaugeTip(g) {
  const t = g.totals || {};
  return `<b>${esc(shortName(g.name))}</b><br><span style="color:#8a93a1">ID ${esc(g.id)}${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}</span><br>Last 24 h <b>${fmt(t.h24)} in</b> · Season ${fmt(t.season)} in`;
}
function clearResults(msg) {
  state.result = null;
  state.reqId = (state.reqId || 0) + 1;            // invalidate any analysis still in flight
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  $("results").innerHTML = msg ? `<p class="hint" style="font-size:14px">${esc(msg)}</p>` : "";
  history.replaceState(null, "", location.pathname + location.search);
}
function setSite(lat, lon, msg) {
  // a new location invalidates the previous analysis: never leave another site's result on screen
  state.site = { lat, lon };
  state.siteElev = null;
  state.event = null;
  clearResults("Finding storms near the new location…");
  if (!siteMarker) {
    siteMarker = L.marker([lat, lon], { icon: siteIcon, draggable: true, title: "Project site", zIndexOffset: 1000 }).addTo(map);
    siteMarker.on("dragend", () => { const p = siteMarker.getLatLng(); setSite(p.lat, p.lng, "Pin moved ·"); findStorms(); });
  } else siteMarker.setLatLng([lat, lon]);
  hint($("locStatus"), `${msg ? msg + " " : ""}${lat.toFixed(5)}, ${lon.toFixed(5)}`);
  $("btnSite").disabled = false;
}
map.on("click", (e) => { setSite(e.latlng.lat, e.latlng.lng, "Map point ·"); findStorms(); });

// ------------------------------------------------------------------ boot: gauges + status
async function boot() {
  try {
    const [gauges, status] = await Promise.all([getJSON("gauges.json"), getJSON("status.json")]);
    state.gauges = gauges;
    state.status = status;
    gauges.forEach((g) => (state.gmap[g.id] = g));
    for (const g of gauges) {
      const m = L.circleMarker([g.lat, g.lon], MARKER.base).addTo(map);
      m.bindTooltip(gaugeTip(g), { direction: "top", offset: [0, -4] });
      m.on("click", (e) => { L.DomEvent.stopPropagation(e); setSite(g.lat, g.lon, `At ${shortName(g.name)} ·`); findStorms(); });
      state.markers[g.id] = m;
    }
    renderStatus();
    if (!(await applyPermalink())) renderIntro();
  } catch (e) {
    $("results").innerHTML = note("error", "Could not load the data files: " + e.message);
  }
}
function renderStatus() {
  const s = state.status, c = s.collector || {};
  const chip = $("archiveChip");
  chip.classList.toggle("live", !!c.last_run_utc && (Date.now() - new Date(c.last_run_utc)) < 45 * 60000);
  $("archiveText").textContent = `${s.n_gauges} gauges · updated ${ago(s.data_as_of_utc)}`;
  chip.title = `Public archive: ${s.n_records.toLocaleString()} records since ${s.archive_start ? tlabel(s.archive_start) : "–"}\n` +
    `${s.n_storms} storms detected (${s.dry_gap_h}-h dry gap)\nCollector: ${c.last_mode || "–"}, ${ago(c.last_run_utc)}` +
    `${c.main_page_ok === false ? "\nDPW main page was incomplete on the last run (polite sweep mode)" : ""}`;
}

// ------------------------------------------------------------------ location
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
function looksLikeCoords(s) { return /^[\s\-+0-9.,°'"NSEWnsewdms:]+$/.test(s) && (s.match(/\d+(\.\d+)?/g) || []).length >= 2; }
async function locate() {
  const q = $("locInput").value.trim();
  $("locMatches").innerHTML = "";
  if (!q) return;
  const btn = $("btnLocate");
  busy(btn, true);
  try {
    if (looksLikeCoords(q)) {
      const c = parseCoords(q);
      setSite(c.lat, c.lon, c.warn.join(" "));
      map.setView([c.lat, c.lon], 14);
      findStorms();
      return;
    }
    hint($("locStatus"), "Searching…");
    const url = "https://nominatim.openstreetmap.org/search?format=jsonv2&limit=5&countrycodes=us&viewbox=-119.0,34.9,-117.6,33.3&q=" + encodeURIComponent(q);
    const res = await (await fetch(url, { headers: { "Accept-Language": "en" } })).json();
    if (!res.length) { hint($("locStatus"), "No match. Try a simpler address or coordinates, or click the map.", true); return; }
    // de-duplicate (Nominatim often returns the same address as both a building and an address point)
    const seen = new Set(), matches = [];
    for (const r of res) {
      const m = { address: r.display_name, lat: +r.lat, lon: +r.lon };
      const key = m.address + "|" + m.lat.toFixed(3) + "," + m.lon.toFixed(3);
      if (!seen.has(key) && !matches.some((x) => x.address === m.address && haversineMi(x.lat, x.lon, m.lat, m.lon) < 0.1)) { seen.add(key); matches.push(m); }
    }
    if (matches.length === 1) { pickMatch(matches[0]); return; }
    hint($("locStatus"), "Select a match (search by OpenStreetMap Nominatim):");
    for (const m of matches) {
      const b = document.createElement("button");
      const dup = matches.filter((x) => x.address === m.address).length > 1;
      b.type = "button"; b.textContent = m.address + (dup ? `  (${m.lat.toFixed(4)}, ${m.lon.toFixed(4)})` : ""); b.onclick = () => pickMatch(m);
      $("locMatches").appendChild(b);
    }
  } catch (e) { hint($("locStatus"), e.message, true); }
  finally { busy(btn, false); }
}
function pickMatch(m) {
  $("locMatches").innerHTML = "";
  setSite(m.lat, m.lon, m.address.split(",").slice(0, 3).join(",") + " ·");
  map.setView([m.lat, m.lon], 15);
  findStorms();
}
$("btnLocate").onclick = locate;
$("locInput").addEventListener("keydown", (e) => { if (e.key === "Enter") locate(); });

// ------------------------------------------------------------------ site overview (client-side)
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
async function findStorms(opts = {}) {
  if (!state.site) return;
  const btn = $("btnSite");
  busy(btn, true);
  try {
    const { lat, lon } = state.site;
    const ranked = state.gauges.map((g) => ({ ...g, distance_mi: haversineMi(lat, lon, g.lat, g.lon), ok: gaugeOk(g) }))
      .sort((a, b) => a.distance_mi - b.distance_mi);
    const chosen = ranked.filter((g) => g.ok).slice(0, CFG.nGauges);
    const primary = chosen[0];
    const gs = primary ? await getJSON(`gauge/${primary.id}.json`) : { storms: [] };
    state.siteInfo = { gauges: chosen, primary_id: primary && primary.id, events: gs.storms, warnings: siteWarnings(lat, lon, ranked[0].distance_mi) };
    renderSite(state.siteInfo, opts);
    hint($("siteStatus"), gs.storms.length ? "" : "No storms at the nearest gauge in the archive.");
  } catch (e) { hint($("siteStatus"), e.message, true); }
  finally { busy(btn, false); }
}
$("btnSite").onclick = () => findStorms();

async function primaryChanged(id) {
  const keep = state.event && state.event.storm;
  const gs = await getJSON(`gauge/${id}.json`);
  state.siteInfo.primary_id = id;
  state.siteInfo.events = gs.storms;
  renderEvents(state.siteInfo, { storm: keep });   // stay on the same storm if this gauge recorded it
}
function renderSite(d, opts = {}) {
  $("siteWarnings").innerHTML = d.warnings.map((w) => note("warn", w)).join("");
  let gh = `<div class="sublabel"><span class="kicker">Nearest gauges</span><span class="kicker">cite · compare</span></div><div class="rows">`;
  d.gauges.forEach((g) => {
    const bucket = g.bucket_in ? (g.bucket_in > 0.02 ? "1 mm bucket" : "0.01 in bucket") : "";
    const checked = !opts.gauges || opts.gauges.includes(g.id);
    gh += `<label class="row g-row">
      <span class="ctrls"><input type="radio" name="primary" value="${esc(g.id)}" ${g.id === (opts.primary || d.primary_id) ? "checked" : ""} aria-label="Cite this gauge">
      <input type="checkbox" class="cmp" value="${esc(g.id)}" ${checked ? "checked" : ""} aria-label="Compare"></span>
      <span><div class="t1">${esc(shortName(g.name))}</div><div class="t2">${fmt(g.distance_mi, 1)} mi${bucket ? " · " + bucket : ""}${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}</div></span>
      <span class="fresh">${ago(g.last_pull_utc)}</span></label>`;
  });
  $("gaugeList").innerHTML = gh + `</div>`;
  $("gaugeList").querySelectorAll("input").forEach((i) => i.addEventListener("change", (e) => {
    styleMarkers(); drawLinks();
    if (e.target.name === "primary") {
      const cb = $("gaugeList").querySelector(`input.cmp[value="${e.target.value}"]`); if (cb) cb.checked = true;
      primaryChanged(e.target.value);              // reloads that gauge's storms, then re-analyses
    } else if (state.event) analyzeStorm({ silent: true });   // comparison set changed
  }));
  renderEvents(d, opts);
  styleMarkers();
  drawLinks(!opts.noFit);
}
function renderEvents(d, opts = {}) {
  const el = $("eventList");
  const maxD = Math.max(0.01, ...d.events.map((e) => e.depth_in));
  const pname = shortName((state.gmap[d.primary_id] || {}).name || "primary gauge");
  let eh = `<div class="sublabel"><span class="kicker">Storms at ${esc(pname)}</span><span class="kicker">${d.events.length}</span></div>`;
  if (!d.events.length) eh += `<p class="hint">No storms recorded at this gauge.</p>`;
  else {
    eh += `<div class="rows">`;
    d.events.forEach((ev, i) => {
      const p = dparts(ev.start), sameDay = dparts(ev.start).key === dparts(ev.end).key;
      const chips = (ev.ongoing ? '<span class="chip warn">Ongoing</span>' : "") + (ev.lumps ? '<span class="chip">Delayed data</span>' : "");
      const w = ev.worst;
      eh += `<div class="row e-row" data-ev="${i}" tabindex="0" role="button" aria-label="Storm ${esc(evRange(ev.start, ev.end))}">
        <div class="e-date"><div class="d">${p.day}</div><div class="m">${p.mon}</div></div>
        <div class="e-main"><div class="depth">${fmt(ev.depth_in)} in<small>${fmt(ev.duration_h, 1)} h · ${esc(tlabel(ev.start, false))}${sameDay ? "" : " → " + esc(tlabel(ev.end))}</small>${chips ? `<span class="tagline">${chips}</span>` : ""}</div>
          <div class="e-bar"><span style="width:${(100 * ev.depth_in) / maxD}%"></span></div></div>
        ${w ? `<span class="badge ${badgeClass(w.rank)}" title="Worst recurrence interval: ${esc(w.label)} at ${esc(w.duration)}">${esc(w.short)}</span>` : "<span></span>"}</div>`;
    });
    eh += `</div>`;
  }
  el.innerHTML = eh;
  el.querySelectorAll(".row").forEach((it) => {
    const pick = () => { selectEvent(d.events[+it.dataset.ev], it); if (isMobile()) setPanel(false); };   // phones: reveal results
    it.onclick = pick;
    it.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); } };
  });
  $("stepAnalyze").classList.remove("hidden");
  const idx = opts.storm ? d.events.findIndex((e) => e.storm === opts.storm) : 0;
  if (d.events.length) selectEvent(d.events[Math.max(0, idx)], el.querySelector(`.row[data-ev="${Math.max(0, idx)}"]`));
  else clearResults("No storms recorded at this gauge in the archive.");
}
function drawLinks(fit = false) {
  linkLayer.clearLayers();
  if (!state.site || !state.siteInfo) return;
  const ids = selectedGaugeIds();
  const gs = state.siteInfo.gauges.filter((g) => ids.includes(g.id)).sort((a, b) => ids.indexOf(a.id) - ids.indexOf(b.id));
  gs.forEach((g, i) => L.polyline([[state.site.lat, state.site.lon], [g.lat, g.lon]],
    { color: i === 0 ? C.accent : "#ffffff", weight: i === 0 ? 3 : 1.5, dashArray: i === 0 ? null : "3 6", opacity: 0.95, interactive: false }).addTo(linkLayer));
  if (fit && gs.length) map.fitBounds(L.latLngBounds([[state.site.lat, state.site.lon], ...gs.map((g) => [g.lat, g.lon])]).pad(0.35));
}
async function selectEvent(ev, el) {
  document.querySelectorAll("#eventList .row").forEach((x) => x.classList.remove("sel"));
  if (el) el.classList.add("sel");
  state.event = ev;
  updateFab();
  $("stormWindow").innerHTML = `<div class="kicker">Countywide storm window</div><b>${esc(ev.storm)}</b><p class="hint">Loading…</p>`;
  try {
    const s = await getJSON(`storm/${ev.storm}/summary.json`);
    if (state.event !== ev) return;                // user already picked something else
    ev.window = s;
    $("stormWindow").innerHTML = `<div class="kicker">Countywide storm window</div><b>${esc(evRange(s.start, s.end))}</b>
      <p class="hint">${fmt(s.duration_h, 1)} h · every gauge is analysed over this same window, padded 24 h for the longest duration.</p>`;
  } catch { /* summary may be missing for tiny storms */ }
  analyzeStorm({ silent: true });                  // results always follow the selected site + storm
}
function selectedGaugeIds() {
  const p = document.querySelector("input[name=primary]:checked");
  const cmp = [...document.querySelectorAll("input.cmp:checked")].map((c) => c.value);
  return p ? [p.value, ...cmp.filter((x) => x !== p.value)] : cmp;
}

// ------------------------------------------------------------------ analysis (assembled from pre-built files)
async function siteElevation() {
  // USGS EPQS can be slow: never let it hold up results (3-s limit; the elevation check is skipped if it times out)
  if (state.siteElev != null || !state.site) return state.siteElev;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 3000);
  try {
    const r = await (await fetch(`https://epqs.nationalmap.gov/v1/json?x=${state.site.lon}&y=${state.site.lat}&units=Feet&wkid=4326&includeDate=false`, { signal: ctl.signal })).json();
    const v = +r.value;
    state.siteElev = v > -1000 ? v : null;
  } catch { state.siteElev = null; }
  finally { clearTimeout(timer); }
  return state.siteElev;
}
async function analyzeStorm(opts = {}) {
  if (!state.event) return;
  const ids = selectedGaugeIds();
  if (!ids.length) { hint($("stormStatus"), "Select at least one gauge.", true); return; }
  const btn = $("btnAnalyze");
  busy(btn, true);
  const token = state.reqId = (state.reqId || 0) + 1;   // only the latest request may render
  try {
    const sid = state.event.storm;
    const [summary, siteElev, ...files] = await Promise.all([getJSON(`storm/${sid}/summary.json`), siteElevation(),
      ...ids.map((id) => getJSON(`storm/${sid}/${id}.json`).catch(() => null))]);
    const info = Object.fromEntries(state.siteInfo.gauges.map((g) => [g.id, g]));
    const gauges = ids.map((id, i) => {
      const meta = info[id] || state.gmap[id], f = files[i];
      const base = { id, name: meta.name, short: meta.short, distance_mi: meta.distance_mi, elev_ft: meta.elev_ft, bucket_in: meta.bucket_in };
      if (!f) return { ...base, error: "No record at this gauge for this storm window." };
      const g = { ...f, ...base, flags: [...(f.flags || [])] };
      if (siteElev != null && g.elev_ft != null && Math.abs(siteElev - g.elev_ft) > CFG.elevDiffFt)
        g.flags.push({ level: "warn", msg: `Gauge elevation (${Math.round(g.elev_ft)} ft) differs from the site (${Math.round(siteElev)} ft) by more than ${CFG.elevDiffFt} ft.` });
      if (g.distance_mi > CFG.farMi) g.flags.push({ level: "warn", msg: `Gauge is ${g.distance_mi.toFixed(1)} mi from the site.` });
      return g;
    });
    const valid = gauges.filter((g) => g.durations && g.durations.length);
    valid.forEach((g) => {   // neighbour comparison
      const others = valid.filter((o) => o !== g).map((o) => o.event_total_in).sort((a, b) => a - b);
      if (others.length < 2) return;
      const med = others.length % 2 ? others[(others.length - 1) / 2] : (others[others.length / 2 - 1] + others[others.length / 2]) / 2;
      if (med >= 0.2 && g.event_total_in < 0.3 * med) g.flags.push({ level: "warn", msg: `Storm total (${fmt(g.event_total_in)} in) is far below nearby gauges (median ${fmt(med)} in): possible clogged gauge or very localized rain.` });
      else if (med >= 0.1 && g.event_total_in > 3 * med) g.flags.push({ level: "warn", msg: `Storm total (${fmt(g.event_total_in)} in) is far above nearby gauges (median ${fmt(med)} in).` });
    });
    const p = valid[0];
    if (p) extremeCheck(p, valid.slice(1));
    let headline = null;
    if (p) {
      const d = Object.fromEntries(p.durations.map((x) => [x.duration, x]));
      headline = { gauge_id: p.id, gauge_name: p.name, distance_mi: p.distance_mi, event_total_in: p.event_total_in, event_total_excl_in: p.event_total_excl_in,
        peak15: d["15-min"], peak60: d["60-min"], d24: d["24-hr"], worst: p.worst, ongoing: summary.ongoing };
    }
    const result = { mode: "static", storm: sid, event: { start: summary.start, end: summary.end, duration_h: summary.duration_h }, headline, gauges,
      site: { ...state.site, elev_ft: siteElev }, site_warnings: state.siteInfo.warnings, outages: summary.outages || [],
      disclaimer: state.status.disclaimer, noaa_version: (p && p.pfds && p.pfds.version) || state.status.noaa_version,
      analyzed_at: state.status.data_as_of_utc };
    if (token !== state.reqId) return;               // a newer request superseded this one
    renderResults(result, opts);
    writePermalink();
  } catch (e) { if (token === state.reqId) $("results").innerHTML = note("error", e.message); }
  finally { if (token === state.reqId) busy(btn, false); }
}

// Extreme-value QC: anything beyond NOAA's 100-yr depth must be verified before it is cited.
// NOAA's long-return-period estimates are the least certain part of the table, and a single
// gauge can malfunction, so report whether nearby gauges corroborate it.
function extremeCheck(p, others) {
  const worst = p.durations.reduce((a, b) => ((b.ri.value || 0) > (a.ri.value || 0) ? b : a), p.durations[0]);
  if (!worst || !(worst.ri.value >= 100)) return;
  const peers = others.map((g) => g.durations.find((x) => x.duration === worst.duration)).filter(Boolean);
  const strong = peers.filter((x) => (x.ri.value || 0) >= 25).length;
  const verdict = !peers.length ? "No comparison gauges are selected, so it cannot be corroborated here."
    : strong ? `${strong} of ${peers.length} selected nearby gauge(s) also exceeded the 25-yr depth at this duration, so the reading is corroborated.`
    : `None of the ${peers.length} selected nearby gauge(s) exceeded the 25-yr depth at this duration, so it is NOT corroborated: treat with caution and check the raw record.`;
  p.flags.unshift({ level: "warn", msg: `Extreme value: the ${worst.duration} depth (${fmt(worst.depth_in)} in) is beyond NOAA's 100-year estimate (${worst.ri.label}). ${verdict} NOAA's estimates are least certain at these return periods; verify against the raw gauge record (Download data) before citing.` });
}
$("btnAnalyze").onclick = () => analyzeStorm();

// ------------------------------------------------------------------ permalinks + download
function writePermalink() {
  if (!state.site || !state.event) return;
  const ids = selectedGaugeIds();
  const h = `site=${state.site.lat.toFixed(5)},${state.site.lon.toFixed(5)}&storm=${state.event.storm}&g=${ids.join(",")}`;
  history.replaceState(null, "", "#" + h);
}
async function applyPermalink() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (!h.get("site")) return false;
  const [lat, lon] = h.get("site").split(",").map(Number);
  if (!isFinite(lat) || !isFinite(lon)) return false;
  setSite(lat, lon, "Shared link ·");
  // selecting the linked storm triggers the analysis automatically
  await findStorms({ storm: h.get("storm"), gauges: (h.get("g") || "").split(",").filter(Boolean), primary: (h.get("g") || "").split(",")[0] || null });
  return true;
}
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
  const blob = new Blob([JSON.stringify(out, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `storm-${d.storm}-${d.site.lat.toFixed(4)}_${d.site.lon.toFixed(4)}.json`;
  a.click();
  URL.revokeObjectURL(a.href);
}
const linkIcon = `<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M8.5 11.5a3 3 0 0 0 4.2 0l2.6-2.6a3 3 0 0 0-4.2-4.2L10 5.8M11.5 8.5a3 3 0 0 0-4.2 0L4.7 11.1a3 3 0 0 0 4.2 4.2l1.1-1.1" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>`;

// ------------------------------------------------------------------ results rendering
function rangeText(d, key, unit = " in", digits = 2) {
  const a = d[key], b = d[key + "_excl"];
  if (d.has_range && b != null && Math.abs(a - b) > 1e-6) return `${fmt(Math.min(a, b), digits)}–${fmt(Math.max(a, b), digits)}${unit}`;
  return `${fmt(a, digits)}${unit}`;
}
function riRange(d) {
  if (!d) return "–";
  if (d.has_range && d.ri_excl && d.ri_excl.label !== d.ri.label) return `${d.ri_excl.label} to ${d.ri.label}`;
  return d.ri.label;
}
function rank(ri) { return ri.value != null ? ri.value : ri.pct_1yr != null ? (ri.pct_1yr / 100) * 0.999 : 0; }
function riMeter(d) {
  if (!d || !d.ri) return "";
  const W = 200, lo = Math.log(0.5), hi = Math.log(200);
  const x = (t) => Math.max(0, Math.min(W, (W * (Math.log(Math.max(t, 0.5)) - lo)) / (hi - lo)));
  const vx = x(rank(d.ri));
  let band = "";
  if (d.has_range && d.ri_excl) { const a = x(rank(d.ri_excl)); band = `<rect x="${Math.min(a, vx)}" y="5" width="${Math.abs(vx - a)}" height="6" rx="3" fill="${C.accent}" opacity=".22"/>`; }
  return `<svg class="meter" viewBox="0 0 ${W} 26" preserveAspectRatio="none" role="img" aria-label="Recurrence interval scale: ${esc(d.ri.label)}">
    <line x1="0" y1="8" x2="${W}" y2="8" stroke="${C.rule}" stroke-width="2"/><line x1="0" y1="8" x2="${vx}" y2="8" stroke="${C.accent}" stroke-width="2.5"/>${band}
    ${[1, 2, 5, 10, 25, 100].map((t) => `<line x1="${x(t)}" y1="5" x2="${x(t)}" y2="11" stroke="#c4cad2" stroke-width="1"/><text x="${x(t)}" y="23" font-size="8.5" text-anchor="middle" fill="${C.muted}" font-family="Inter, sans-serif">${t}</text>`).join("")}
    <circle cx="${vx}" cy="8" r="4.5" fill="${C.accent}" stroke="#fff" stroke-width="2"/></svg>`;
}
function headlineText(w, wd) {
  const ri = w.ri, rx = w.ri_excl;
  if (ri.label === "< 1-yr") return `Below a <em>1-year</em> storm`;
  // precise claim: the depth exceeded NOAA's 1,000-yr point estimate at one duration (not "rarer than")
  if (ri.label.startsWith(">")) return `Beyond NOAA's <em>1,000-year</em> depth`;
  if (wd && wd.has_range && rx && rx.label !== ri.label) return `≈ <em>${rx.value != null ? niceT(rx.value) : "<1"}–${niceT(ri.value)}</em>-year storm`;
  return `≈ <em>${niceT(ri.value)}</em>-year storm`;
}
function deck(d, h, wd) {
  const w = h.worst, g = shortName(h.gauge_name);
  const durWord = { "15-min": "15-minute", "60-min": "1-hour", "3-hr": "3-hour", "6-hr": "6-hour", "24-hr": "24-hour" }[w.duration] || w.duration;
  if (w.ri.label === "< 1-yr")
    return `No duration reached the NOAA 1-year depth. The closest was the <b>${durWord}</b> total, ${esc(w.ri.pct_1yr)}% of the 1-year depth. The storm dropped <b>${fmt(h.event_total_in)} in</b> over ${fmt(d.event.duration_h, 1)} h at ${esc(g)}, ${fmt(h.distance_mi, 1)} mi from the site.`;
  const prim = d.gauges.find((x) => x.id === h.gauge_id);
  const row = prim && prim.pfds && prim.pfds.depth_in[w.duration];
  const rarity = w.ri.label.startsWith(">") && row
    ? `above the NOAA Atlas 14 1,000-year depth for that duration (${fmt(row[row.length - 1])} in). That is the edge of NOAA's table, where its estimates are least certain, so read it as "extreme", not as a precise return period`
    : `a ${esc(riRange(wd))} event relative to NOAA Atlas 14`;
  return `The most severe part was the <b>${durWord}</b> burst starting ${esc(tlabel(wd.window_start))}: <b>${rangeText(wd, "depth_in")}</b> (${fmt(wd.intensity_inhr)} in/hr), ${rarity}. Storm total <b>${fmt(h.event_total_in)} in</b> at ${esc(g)}, ${fmt(h.distance_mi, 1)} mi from the site.`;
}
function sparkline(hy) {
  if (!hy || !hy.length) return "";
  const max = Math.max(...hy.map((b) => b.depth_in), 0.01);
  const peak = hy.reduce((a, b) => (b.depth_in > a.depth_in ? b : a), hy[0]);
  return `<div class="spark" aria-hidden="true">${hy.map((b) => `<i class="${b.lump ? "lump" : ""}" style="height:${Math.max(1, (100 * b.depth_in) / max)}%"></i>`).join("")}</div>
    <div class="spark-cap"><span>${esc(tlabel(hy[0].t))}</span><span>peak ${fmt(peak.depth_in)} in / 15 min</span><span>${esc(tlabel(hy[hy.length - 1].t, false))}</span></div>`;
}
function stat(label, value, d, sub) {
  return `<div class="stat"><div class="kicker">${esc(label)}</div><div class="v">${value}</div>${d ? `<div class="ri">${esc(riRange(d))}</div>` : ""}<div class="s">${sub || ""}</div>${d ? riMeter(d) : ""}</div>`;
}
function secHead(n, title, dek) { return `<div class="sec-head"><span class="n">${n}</span><h3>${esc(title)}</h3></div>${dek ? `<p class="dek">${dek}</p>` : ""}`; }

function renderResults(d, opts = {}) {
  state.result = d;
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  const h = d.headline;
  const prim = d.gauges.find((g) => g.durations && g.durations.length);
  let html = `<div class="bar">
    <span class="ev">${esc(evRange(d.event.start, d.event.end))}</span><span class="sep"></span><span>${h ? esc(shortName(h.gauge_name)) : "No data"}</span>
    <span class="grow"></span><span class="fresh">Data as of ${esc(tlabel(d.analyzed_at))}</span>
    <button class="btn btn-sm" id="btnCopy" type="button">${linkIcon}Copy link</button>
    <button class="btn btn-sm" id="btnDownload" type="button" title="Download this analysis as JSON">Download data</button>
  </div>`;
  if (h && h.ongoing) html += `<div class="banner"><b>Provisional</b> — this storm may still be in progress or data may still be arriving. Results update automatically as the archive is refreshed.</div>`;
  if (!h) {
    html += `<div class="notes-box">${note("error", "No selected gauge has data for this storm.")}${d.gauges.filter((g) => g.error).map((g) => note("warn", `${shortName(g.name)}: ${g.error}`)).join("")}</div>`;
    $("results").innerHTML = html;
    bindBar();
    return;
  }
  const w = h.worst, wd = prim.durations.find((x) => x.duration === w.duration);
  const sameDay = dparts(d.event.start).key === dparts(d.event.end).key;
  const dateKick = sameDay ? new Date(d.event.start).toLocaleDateString("en-US", { timeZone: TZ, month: "long", day: "numeric", year: "numeric" })
    : `${new Date(d.event.start).toLocaleDateString("en-US", { timeZone: TZ, month: "short", day: "numeric" })} – ${new Date(d.event.end).toLocaleDateString("en-US", { timeZone: TZ, month: "short", day: "numeric", year: "numeric" })}`;
  html += `<div class="hero fade-in">
      <div><div class="kicker">${esc(dateKick)} · ${esc(shortName(h.gauge_name))} · ${fmt(h.distance_mi, 1)} mi from site</div>
        <h1>${headlineText(w, wd)}</h1><p class="deck">${deck(d, h, wd)}</p></div>
      <div>${sparkline(prim.hyetograph)}</div></div>
    <div class="stats fade-in">
      ${stat("Peak 15-min intensity", `${fmt(h.peak15.intensity_inhr)}<small>in/hr</small>`, h.peak15, `${rangeText(h.peak15, "depth_in")} in 15 min`)}
      ${stat("Peak 1-hour", `${rangeText(h.peak60, "depth_in", "")}<small>in</small>`, h.peak60, `from ${esc(tlabel(h.peak60.window_start))}`)}
      ${stat("Max 24-hour", `${rangeText(h.d24, "depth_in", "")}<small>in</small>`, h.d24, `from ${esc(tlabel(h.d24.window_start))}`)}
      ${stat("Storm total", `${h.event_total_excl_in !== h.event_total_in ? fmt(h.event_total_excl_in) + "–" : ""}${fmt(h.event_total_in)}<small>in</small>`, null, `over the ${fmt(d.event.duration_h, 1)} h storm window`)}
    </div>
    <p class="lede">Recurrence intervals: NOAA Atlas 14 partial-duration estimates at the gauge. Scale under each value runs 1 → 100 years (log).</p>`;
  html += `<section class="sec">${secHead("01", "Rainfall over time", `${esc(shortName(h.gauge_name))}, Pacific time. Bars are 15-minute totals.`)}
    <div class="charts">
      <div class="fig"><h4>15-minute rainfall</h4><div class="cap">Depth per 15 minutes (in)</div><div class="canvaswrap"><canvas id="cHyeto"></canvas></div>
        ${(prim.hyetograph || []).some((b) => b.lump) ? `<div class="key"><span><i style="background:${C.accent}"></i>Rainfall</span><span><i style="background:${C.lump}"></i>Delayed data · timing uncertain</span></div>` : ""}</div>
      <div class="fig"><h4>Cumulative rainfall</h4><div class="cap">Mass curve (in)</div><div class="canvaswrap"><canvas id="cMass"></canvas></div></div>
    </div></section>`;
  html += `<section class="sec">${secHead("02", "How rare was it?", "This storm's maximum depth at each duration (dots) against NOAA Atlas 14 depth–duration–frequency curves at the gauge. Log–log axes.")}
    <div class="fig"><div class="canvaswrap tall"><canvas id="cDDF"></canvas></div><div class="key"><span><i style="background:${C.ink};border-radius:50%"></i>This storm</span><span><i style="background:linear-gradient(90deg,${C.ramp[0]},${C.ramp[6]})"></i>NOAA return periods, 1 → 100 yr</span></div></div></section>`;
  html += comparisonTable(d);
  // most important first: gauge warnings (incl. extreme-value checks), then site, then informational notes
  const lvl = { error: 0, warn: 1, info: 2 };
  const notes = [...[...prim.flags].sort((a, b) => lvl[a.level] - lvl[b.level]).map((f) => note(f.level, f.msg)),
    ...d.site_warnings.map((m) => note("warn", m)), ...d.outages.map((m) => note("info", m)), ...(prim.notes || []).map((n) => note("info", n))];
  html += `<section class="sec">${secHead("04", "Data quality", "Automated checks on the cited gauge's record for this storm.")}<div class="notes-box">${notes.length ? notes.join("") : note("info", "No issues detected.")}</div></section>`;
  html += `<section class="sec">${secHead("05", "Details", "Per-gauge duration tables and the NOAA frequency tables used.")}`;
  d.gauges.forEach((g, i) => (html += gaugeDetail(g, i === 0)));
  html += `</section>`;
  html += `<footer class="colophon">
      <div><b>Source</b><br>Rain: LA County Public Works gauge telemetry, archived in <a href="${REPO}" target="_blank" rel="noopener">the open repository</a><br>${esc(d.noaa_version || "NOAA Atlas 14")} · partial-duration series<br>Storm ${esc(d.storm)} · data as of ${esc(tlabel(d.analyzed_at))}</div>
      <div><b>Limitations</b><br>${esc(d.disclaimer)}</div></footer>`;
  $("results").innerHTML = html;
  bindBar();
  drawCharts(prim);
  if (!opts.silent) $("results").scrollIntoView({ behavior: "smooth", block: "start" });
}
function bindBar() {
  if ($("btnCopy")) $("btnCopy").onclick = (e) => copyLink(e.currentTarget);
  if ($("btnDownload")) $("btnDownload").onclick = downloadData;
}
function comparisonTable(d) {
  const gs = d.gauges.filter((g) => g.durations && g.durations.length);
  if (gs.length < 2) return "";
  let t = `<section class="sec">${secHead("03", "Nearby gauges", "The same storm window at each selected gauge: maximum depth (in) and recurrence interval. The spread shows how representative the cited gauge is.")}<div class="tablewrap"><table><thead><tr><th>Duration</th>`;
  gs.forEach((g, i) => (t += `<th class="${i === 0 ? "primary" : ""}">${i === 0 ? "Cited · " : ""}${esc(shortName(g.short || g.name))}<span class="sub">${fmt(g.distance_mi, 1)} mi${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}</span></th>`));
  t += `</tr></thead><tbody>`;
  gs[0].durations.forEach((_, k) => {
    t += `<tr><td class="strong">${esc(gs[0].durations[k].duration)}</td>`;
    gs.forEach((g, i) => { const x = g.durations[k]; t += `<td class="${x.touches_lump ? "flagged" : ""}${i === 0 ? " strong" : ""}">${rangeText(x, "depth_in", "")}<span class="sub">${esc(riRange(x))}</span></td>`; });
    t += `</tr>`;
  });
  return t + `<tr><td class="strong">Storm total</td>${gs.map((g, i) => `<td class="${i === 0 ? "strong" : ""}">${fmt(g.event_total_in)}</td>`).join("")}</tr></tbody></table></div></section>`;
}
function gaugeDetail(g, open) {
  const meta = `${fmt(g.distance_mi, 1)} mi${g.elev_ft != null ? ` · ${Math.round(g.elev_ft)} ft` : ""}${g.bucket_in ? ` · ${g.bucket_in > 0.02 ? "1 mm" : "0.01 in"} bucket` : ""} · ID ${esc(g.id)}`;
  let s = `<details class="fold" ${open ? "open" : ""}><summary><span class="t">${esc(shortName(g.name))}</span><span class="m">${meta}</span></summary><div class="body">`;
  if (g.error) return s + note("error", g.error) + `</div></details>`;
  if (!open && (g.flags || []).length) s += `<div class="notes-box">${g.flags.map((f) => note(f.level, f.msg)).join("")}</div>`;
  if (g.durations && g.durations.length) {
    s += `<div class="tablewrap"><table><thead><tr><th>Duration</th><th>Max depth (in)</th><th>Intensity (in/hr)</th><th>Recurrence interval</th><th>Window (Pacific)</th><th>Notes</th></tr></thead><tbody>`;
    g.durations.forEach((x) => {
      const n = [x.touches_lump && "delayed data (range)", x.touches_gap && "missing telemetry", x.incomplete && "exceeds record"].filter(Boolean).join(", ");
      s += `<tr><td class="strong">${esc(x.duration)}</td><td class="${x.touches_lump ? "flagged" : ""}">${rangeText(x, "depth_in", "", 3)}</td><td>${fmt(x.intensity_inhr)}</td><td>${esc(riRange(x))}</td><td>${esc(tlabel(x.window_start))} – ${esc(tlabel(x.window_end, false))}</td><td>${esc(n)}</td></tr>`;
    });
    s += `</tbody></table></div>`;
  }
  if (g.pfds) {
    const durs = ["15-min", "60-min", "3-hr", "6-hr", "24-hr"], p = g.pfds;
    s += `<div class="sublabel"><span class="kicker">NOAA Atlas 14 at this gauge · depth (in)</span><span class="kicker">${esc(p.series)}</span></div><div class="tablewrap"><table><thead><tr><th>Duration</th>${p.aris.map((a) => `<th>${a}-yr</th>`).join("")}</tr></thead><tbody>`;
    durs.forEach((dn) => { const r = p.depth_in[dn]; if (r) s += `<tr><td class="strong">${dn}</td>${r.map((v) => `<td>${fmt(v)}</td>`).join("")}</tr>`; });
    s += `</tbody></table></div>`;
  }
  return s + `</div></details>`;
}

// ------------------------------------------------------------------ charts
function baseOpts() {
  Chart.defaults.font.family = "Inter, system-ui, sans-serif";
  Chart.defaults.font.size = 11;
  Chart.defaults.color = C.muted;
  return { maintainAspectRatio: false, animation: { duration: 500, easing: "easeOutQuart" }, interaction: { mode: "index", intersect: false },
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
function fmtDur(h) { return h < 1 ? `${Math.round(h * 60)}-min` : `${h}-hr`; }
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
  const durMin = { "15-min": 15, "60-min": 60, "3-hr": 180, "6-hr": 360, "24-hr": 1440 };
  const ds = [1, 2, 5, 10, 25, 50, 100].map((T, i) => ({ type: "line", label: `${T}-yr`, endLabel: `${T}-yr`, borderColor: C.ramp[i], borderWidth: T === 100 || T === 10 ? 2 : 1.4,
    pointRadius: 0, pointHitRadius: 6, tension: 0.25,
    data: Object.keys(durMin).filter((k) => p.depth_in[k]).map((k) => ({ x: durMin[k] / 60, y: p.depth_in[k][p.aris.indexOf(T)] })) }));
  ds.push({ type: "line", label: "This storm", showLine: true, borderColor: "rgba(11,18,32,.25)", borderDash: [3, 4], borderWidth: 1,
    data: g.durations.map((x) => ({ x: x.minutes / 60, y: Math.max(x.depth_in, 0.005), lump: x.touches_lump, ri: riRange(x) })),
    pointRadius: 6, pointHoverRadius: 8, pointBackgroundColor: C.ink, pointBorderColor: "#ffffff", pointBorderWidth: 2.5 });
  const o3 = baseOpts();
  o3.layout = { padding: { right: 46, top: 8 } };
  o3.interaction = { mode: "nearest", intersect: false };
  o3.plugins.tooltip.callbacks = { title: () => "", label: (c) => c.dataset.label === "This storm"
    ? `This storm · ${fmtDur(c.raw.x)}: ${c.raw.y.toFixed(2)} in → ${c.raw.ri}${c.raw.lump ? " (range)" : ""}` : `NOAA ${c.dataset.label} · ${fmtDur(c.raw.x)}: ${c.raw.y.toFixed(2)} in` };
  o3.scales.x = { type: "logarithmic", min: 0.22, max: 26, grid: { color: C.rule }, border: { color: C.ink }, title: { display: true, text: "Duration", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [0.25, 1, 3, 6, 24].map((v) => ({ value: v })); }, ticks: { autoSkip: false, maxRotation: 0, callback: (v) => fmtDur(v) } };
  o3.scales.y = { type: "logarithmic", grid: { color: C.rule }, border: { display: false }, title: { display: true, text: "Depth (in)", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20].filter((v) => v >= ax.min && v <= ax.max).map((v) => ({ value: v })); },
    ticks: { autoSkip: false, callback: (v) => String(v) } };
  state.charts.push(new Chart($("cDDF"), { data: { datasets: ds }, options: o3, plugins: [endLabels] }));
}

// ------------------------------------------------------------------ landing view
async function renderIntro() {
  const gs = state.gauges;
  const raining = gs.filter((g) => (g.totals.h1 || 0) > 0).length;
  const wet = gs.filter((g) => (g.totals.h24 || 0) > 0).sort((a, b) => b.totals.h24 - a.totals.h24);
  const key = wet.length ? "h24" : "season";
  const top = (wet.length ? wet : [...gs].sort((a, b) => (b.totals.season || 0) - (a.totals.season || 0))).slice(0, 7);
  const max = Math.max(0.01, ...top.map((g) => g.totals[key] || 0));
  let storms = [];
  try { storms = (await getJSON("storms.json")).slice(0, 5); } catch { /* optional */ }
  $("results").innerHTML = `<div class="intro fade-in">
      <div class="kicker">Storm event lookup · Los Angeles County</div>
      <h1>What storm hit <em>your site?</em></h1>
      <p class="deck">Find the rain gauges nearest a project, pick a storm, and see how rare it was against NOAA Atlas 14: peak intensity, worst recurrence interval and data-quality checks, with a shareable link.</p>
      <div class="how">
        <div><div class="n">01</div><h4>Locate</h4><p>Search an address, paste coordinates, or click the map.</p></div>
        <div><div class="n">02</div><h4>Pick a storm</h4><p>Storms at the nearest gauges, each tagged with its worst recurrence interval.</p></div>
        <div><div class="n">03</div><h4>Analyze</h4><p>Peak 15-min to 24-hr depths vs NOAA, plus a countywide storm map.</p></div>
      </div>
      <div class="now">
        <div class="sec-head"><span class="n">Now</span><h3>${wet.length ? "Rain in the last 24 hours" : "Wettest gauges this season"}</h3></div>
        <div class="now-grid">
          <div><div class="big">${raining}<small>of ${gs.length} gauges</small></div><p class="hint" style="margin-top:8px">recorded rain in the hour before ${esc(tlabel(state.status.data_as_of_utc))}</p></div>
          <div class="wet">${top.map((g) => `<span class="nm" data-g="${esc(g.id)}" title="Analyze at this gauge">${esc(shortName(g.name))}</span><span class="b"><span style="width:${(100 * (g.totals[key] || 0)) / max}%"></span></span><span class="v">${fmt(g.totals[key] || 0)}</span>`).join("")}</div>
        </div>
      </div>
      ${storms.length ? `<div class="now"><div class="sec-head"><span class="n">Recent</span><h3>Latest storms countywide</h3></div>
        <div class="wet" style="grid-template-columns:minmax(0,1fr) auto auto">${storms.map((s) => `<span class="nm" data-s="${esc(s.id)}" data-g="${esc(s.top.id)}">${esc(evRange(s.start, s.end))}</span><span class="v" style="font-weight:400;color:#8a93a1">${s.n_wet} gauges</span><span class="badge ${badgeClass(s.top.worst_rank)}" title="Most severe: ${esc(shortName(s.top.name))}, ${esc(s.top.worst_duration)}">${esc(s.top.worst_label)}</span>`).join("")}</div></div>` : ""}
    </div>`;
  $("results").querySelectorAll(".nm").forEach((el) => (el.onclick = async () => {
    const g = state.gmap[el.dataset.g];
    setSite(g.lat, g.lon, `At ${shortName(g.name)} ·`);
    map.setView([g.lat, g.lon], 13);
    await findStorms({ storm: el.dataset.s });   // selecting the storm runs the analysis
  }));
}

// ------------------------------------------------------------------ countywide storm map
const RI_BINS = [
  { max: 1, label: "< 1-yr", color: "#e3ebf5" }, { max: 2, label: "1–2-yr", color: "#a9cbf3" }, { max: 10, label: "2–10-yr", color: "#4f92e2" },
  { max: 25, label: "10–25-yr", color: "#256abf" }, { max: 100, label: "25–100-yr", color: "#17488a" }, { max: Infinity, label: "≥ 100-yr", color: "#0b1220" },
];
const binFor = (r) => RI_BINS.find((b) => r < b.max) || RI_BINS[RI_BINS.length - 1];
async function stormMap() {
  if (!state.event) return;
  const btn = $("btnStorm");
  busy(btn, true);
  try {
    const d = await getJSON(`storm/${state.event.storm}/summary.json`);
    state.stormMode = true;
    Object.values(state.markers).forEach((m) => { m._storm = "#c9ced5"; });
    for (const r of d.gauges) {
      const m = state.markers[r.id];
      if (!m) continue;
      m._storm = binFor(r.worst_rank ?? -1).color;
      m.setTooltipContent(`<b>${esc(shortName(r.name))}</b><br>Total ${fmt(r.total_in)} in<br>Worst <b>${esc(r.worst_label)}</b> · ${esc(r.worst_duration)}${r.has_range ? `<br>Without delayed data: ${esc(r.worst_excl_label)}` : ""}${r.flags.length ? `<br><span style="color:#a8670f">${r.flags.length} data-quality flag(s)</span>` : ""}`);
    }
    styleMarkers();
    showLegend();
    const top = [...d.gauges].sort((a, b) => b.worst_rank - a.worst_rank)[0];
    hint($("stormStatus"), `${d.gauges.length} of ${state.gauges.length} gauges mapped.${top ? ` Most severe: ${shortName(top.name)}, ${top.worst_label} (${top.worst_duration}).` : ""}`);
    map.fitBounds(L.latLngBounds(d.gauges.map((r) => [r.lat, r.lon])).pad(0.05));
  } catch (err) { hint($("stormStatus"), err.message, true); }
  finally { busy(btn, false); }
}
function showLegend() {
  const el = $("legend");
  el.innerHTML = `<button class="x" type="button" aria-label="Clear storm map">×</button><div class="kicker">Worst recurrence interval</div>` +
    RI_BINS.map((b) => `<div class="r"><span class="sw" style="background:${b.color}"></span>${b.label}</div>`).join("") + `<div class="r"><span class="sw" style="background:#c9ced5"></span>No data</div>`;
  el.classList.remove("hidden");
  el.querySelector(".x").onclick = clearStorm;
}
function clearStorm() {
  state.stormMode = false;
  $("legend").classList.add("hidden");
  for (const g of state.gauges) if (state.markers[g.id]) state.markers[g.id].setTooltipContent(gaugeTip(g));
  styleMarkers();
  hint($("stormStatus"), "");
}
$("btnStorm").onclick = stormMap;

// ------------------------------------------------------------------ layout: collapsible panel, map splitter, map size
const store = {   // per-viewer layout preferences; storage can be unavailable (private mode), so never required
  get(k) { try { return localStorage.getItem("se:" + k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem("se:" + k, v); } catch { /* ignore */ } },
};
const isMobile = () => window.matchMedia("(max-width: 900px)").matches;
function afterLayout() {   // Leaflet must be told when its container changes size
  requestAnimationFrame(() => map.invalidateSize({ pan: false }));
  setTimeout(() => map.invalidateSize({ pan: false }), 320);   // after the CSS transition
}
function setPanel(open, persist = true) {
  $("layout").classList.toggle("collapsed", !open);
  $("controls").inert = !open;
  $("scrim").hidden = !(open && isMobile());
  if (persist && !isMobile()) store.set("panel", open ? "open" : "closed");
  afterLayout();
  if (!persist) return;                            // restoring on load: don't move keyboard focus
  if (open) setTimeout(() => $("btnCollapse").focus({ preventScroll: true }), 50);
  else $("btnExpandPanel").focus({ preventScroll: true });
}
function updateFab() {
  const parts = [];
  if (state.siteInfo && state.siteInfo.primary_id) parts.push(shortName(state.gmap[state.siteInfo.primary_id].name));
  if (state.event) parts.push(new Date(state.event.start).toLocaleDateString("en-US", { timeZone: TZ, month: "short", day: "numeric" }) + " storm");
  $("fabContext").textContent = parts.join(" · ");
}
$("btnCollapse").onclick = () => setPanel(false);
$("btnExpandPanel").onclick = () => setPanel(true);
$("scrim").onclick = () => setPanel(false);
document.addEventListener("keydown", (e) => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement && document.activeElement.tagName);
  if (e.key === "[" && !typing && !e.ctrlKey && !e.metaKey) { e.preventDefault(); setPanel($("layout").classList.contains("collapsed")); }
  if (e.key === "Escape" && isMobile() && !$("layout").classList.contains("collapsed")) setPanel(false);
});

// map height: drag the handle (mouse/touch/pen), arrow keys, double-click to reset; remembered per viewer
const MAP_DEFAULT = () => Math.round(window.innerHeight * 0.42);
const clampMap = (h) => Math.max(180, Math.min(Math.round(window.innerHeight * 0.8), h));
function setMapHeight(h, persist = true) {
  const v = clampMap(h);
  document.documentElement.style.setProperty("--map-h", v + "px");
  if (persist) store.set("mapH", String(v));
  map.invalidateSize({ pan: false });
  updateMapSizeIcon();
  return v;
}
(function initSplitter() {
  const sp = $("splitter");
  let startY = 0, startH = 0, raf = 0;
  sp.addEventListener("pointerdown", (e) => {
    startY = e.clientY; startH = $("map").getBoundingClientRect().height;
    sp.setPointerCapture(e.pointerId); sp.classList.add("dragging"); document.body.classList.add("resizing");
  });
  sp.addEventListener("pointermove", (e) => {
    if (!sp.classList.contains("dragging")) return;
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => setMapHeight(startH + (e.clientY - startY), false));
  });
  const end = () => {
    if (!sp.classList.contains("dragging")) return;
    sp.classList.remove("dragging"); document.body.classList.remove("resizing");
    store.set("mapH", String(Math.round($("map").getBoundingClientRect().height)));
  };
  sp.addEventListener("pointerup", end);
  sp.addEventListener("pointercancel", end);
  sp.addEventListener("dblclick", () => setMapHeight(MAP_DEFAULT()));
  sp.addEventListener("keydown", (e) => {
    const h = $("map").getBoundingClientRect().height;
    if (e.key === "ArrowUp") { e.preventDefault(); setMapHeight(h - 40); }
    if (e.key === "ArrowDown") { e.preventDefault(); setMapHeight(h + 40); }
    if (e.key === "Home") { e.preventDefault(); setMapHeight(MAP_DEFAULT()); }
  });
})();

// one-click map size toggle (compact strip <-> tall map), as a native map control
const ICON_EXPAND = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M7 3H3v4M13 3h4v4M7 17H3v-4M13 17h4v-4" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const ICON_SHRINK = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 7h4V3M17 7h-4V3M3 13h4v4M17 13h-4v4" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';
let mapSizeBtn = null;
const isTall = () => $("map").getBoundingClientRect().height > window.innerHeight * 0.55;
function updateMapSizeIcon() {
  if (!mapSizeBtn) return;
  const tall = isTall();
  mapSizeBtn.innerHTML = tall ? ICON_SHRINK : ICON_EXPAND;
  mapSizeBtn.title = tall ? "Shrink map" : "Enlarge map";
  mapSizeBtn.setAttribute("aria-label", mapSizeBtn.title);
}
L.Control.MapSize = L.Control.extend({
  options: { position: "topright" },
  onAdd() {
    const box = L.DomUtil.create("div", "leaflet-bar map-size");
    mapSizeBtn = L.DomUtil.create("a", "", box);
    mapSizeBtn.href = "#"; mapSizeBtn.setAttribute("role", "button");
    L.DomEvent.disableClickPropagation(box);
    L.DomEvent.on(mapSizeBtn, "click", (e) => {
      L.DomEvent.preventDefault(e);
      setMapHeight(isTall() ? Math.round(window.innerHeight * 0.3) : Math.round(window.innerHeight * 0.72));
    });
    setTimeout(updateMapSizeIcon, 0);
    return box;
  },
});
new L.Control.MapSize().addTo(map);

// restore preferences: panel open by default on desktop, closed (drawer) on phones
(function initLayout() {
  const h = parseInt(store.get("mapH"), 10);
  if (h) setMapHeight(h, false);
  setPanel(isMobile() ? false : store.get("panel") !== "closed", false);
  let wasMobile = isMobile();
  window.addEventListener("resize", () => {
    const m = isMobile();
    if (m !== wasMobile) { wasMobile = m; setPanel(!m, false); }
    afterLayout();
  });
})();

boot();

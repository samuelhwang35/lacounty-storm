/* StormEvents — frontend (vanilla JS + Leaflet + MapLibre labels + Chart.js) */
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 2) => (v == null || isNaN(v) ? "–" : Number(v).toFixed(d));
const shortName = (n) => String(n || "").replace(/ Precip$/i, "");

const C = {
  accent: "#256abf", accentDeep: "#17488a", ink: "#0b1220", ink2: "#434c5b", muted: "#8a93a1", rule: "#e8eaee", lump: "#b8c2ce",
  ramp: ["#a9cbf3", "#7eb0ec", "#4f92e2", "#2f78d0", "#225fae", "#1a4b8c", "#0f3365"],   // ordinal blue: frequent -> rare
};
const state = { site: null, siteInfo: null, event: null, markers: {}, gauges: [], charts: [], result: null,
  refreshing: new Set(), stormMode: false, lastAnalyzeReq: null };

// ------------------------------------------------------------------ helpers
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  let body = null;
  try { body = await r.json(); } catch { /* ignore */ }
  if (!r.ok) { const e = new Error((body && body.detail) || `HTTP ${r.status}`); e.body = body; throw e; }
  return body;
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
function evRange(a, b) {
  return `${tlabel(a)} → ${dparts(a).key === dparts(b).key ? tlabel(b, false) : tlabel(b)}`;
}
function niceT(t) { return t < 10 ? (Math.round(t * 10) / 10).toString() : Math.round(t).toString(); }
function badgeClass(rank) { return rank >= 50 ? "b3" : rank >= 10 ? "b2" : rank >= 1 ? "b1" : ""; }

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

// Hybrid labels: OpenStreetMap vector tiles (OpenFreeMap, no key) rendered client-side by MapLibre GL:
// collision-checked, road-following, zoom-dependent. Curated subset of the "liberty" style, restyled for imagery.
const LABEL_LAYERS = {
  label_city_capital: 1, label_city: 1, label_town: 1, label_village: 1, label_other: 1,
  "highway-name-major": 1, "highway-name-minor": 1, "highway-shield-us-interstate": 1, road_shield_us: 1,
  water_name_point_label: 1, water_name_line_label: 1, airport: 1,
};
async function addLabels() {
  try {
    const style = await (await fetch("https://tiles.openfreemap.org/styles/liberty")).json();
    style.layers = style.layers.filter((l) => LABEL_LAYERS[l.id]).map((l) => {
      if (!/shield/.test(l.id)) {
        l.paint = { ...(l.paint || {}), "text-color": l.id.startsWith("water") ? "#d6e7ff" : "#ffffff",
          "text-halo-color": "rgba(8, 12, 20, 0.85)", "text-halo-width": 1.4, "text-halo-blur": 0.4 };
      }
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
}
addLabels();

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
      m.setStyle({ radius: id === primary ? 9 : 6.5, color: chosen.includes(id) ? C.ink : "#ffffff", weight: id === primary ? 3 : 1.5,
        fillColor: m._storm, fillOpacity: 1 });
    } else m.setStyle(id === primary ? MARKER.primary : chosen.includes(id) ? MARKER.compare : MARKER.base);
    if (chosen.includes(id)) m.bringToFront();
  }
}
function gaugeTip(g) {
  const t = g.totals || {};
  return `<b>${esc(shortName(g.name))}</b><br><span style="color:#8a93a1">ID ${esc(g.id)}</span><br>Last 24 h <b>${fmt(t.h24)} in</b> · Season ${fmt(g.season_total_in)} in`;
}
async function loadGauges() {
  try {
    const d = await api("/api/gauges");
    state.gauges = d.gauges;
    for (const g of d.gauges) {
      const m = L.circleMarker([g.lat, g.lon], MARKER.base).addTo(map);
      m.bindTooltip(gaugeTip(g), { direction: "top", offset: [0, -4] });
      m.on("click", () => { setSite(g.lat, g.lon, `At ${shortName(g.name)} ·`); findStorms(); });
      state.markers[g.id] = m;
    }
    if (!state.result) renderIntro();
  } catch (e) { hint($("locStatus"), "Could not load gauges: " + e.message, true); }
}
function setSite(lat, lon, msg) {
  state.site = { lat, lon };
  if (!siteMarker) {
    siteMarker = L.marker([lat, lon], { icon: siteIcon, draggable: true, title: "Project site", zIndexOffset: 1000 }).addTo(map);
    siteMarker.on("dragend", () => { const p = siteMarker.getLatLng(); setSite(p.lat, p.lng, "Pin moved ·"); findStorms(); });
  } else siteMarker.setLatLng([lat, lon]);
  hint($("locStatus"), `${msg ? msg + " " : ""}${lat.toFixed(5)}, ${lon.toFixed(5)}`);
  $("btnSite").disabled = false;
}
map.on("click", (e) => { setSite(e.latlng.lat, e.latlng.lng, "Map point ·"); findStorms(); });

// ------------------------------------------------------------------ archive status
async function pollStatus() {
  try {
    const s = await api("/api/status");
    const chip = $("archiveChip"), c = s.collector || {};
    chip.classList.toggle("live", c.status === "collecting" || c.status === "polling");
    chip.classList.toggle("err", c.status === "error");
    $("archiveText").textContent = `${s.gauges_archived} gauges archived · checked ${ago(s.last_poll_utc)}`;
    chip.title = `Local archive: ${s.records.toLocaleString()} records\nCollector: ${c.status}` +
      (c.due_last_cycle ? ` (${c.pulled_last_cycle}/${c.due_last_cycle} refreshed this cycle)` : "") +
      (c.last_error ? `\nLast error: ${c.last_error}` : "") + `\nMedian gauge age: ${s.median_age_min ?? "–"} min`;
  } catch { /* ignore */ }
}
setInterval(pollStatus, 20000);

// ------------------------------------------------------------------ location
function looksLikeCoords(s) { return /^[\s\-+0-9.,°'"NSEWnsewdms:]+$/.test(s) && (s.match(/\d+(\.\d+)?/g) || []).length >= 2; }
async function locate() {
  const q = $("locInput").value.trim();
  $("locMatches").innerHTML = "";
  if (!q) return;
  const btn = $("btnLocate");
  busy(btn, true);
  try {
    if (looksLikeCoords(q)) {
      const d = await api("/api/coords?q=" + encodeURIComponent(q));
      setSite(d.lat, d.lon, d.warnings.join(" "));
      map.setView([d.lat, d.lon], 14);
      findStorms();
      return;
    }
    hint($("locStatus"), "Searching…");
    const d = await api("/api/geocode?q=" + encodeURIComponent(q));
    if (!d.matches.length) { hint($("locStatus"), "No match. Try a simpler address or coordinates, or click the map.", true); return; }
    if (d.matches.length === 1) { pickMatch(d.matches[0]); return; }
    hint($("locStatus"), "Select a match:");
    for (const m of d.matches) {
      const b = document.createElement("button");
      b.type = "button"; b.textContent = m.address; b.onclick = () => pickMatch(m);
      $("locMatches").appendChild(b);
    }
  } catch (e) { hint($("locStatus"), e.message, true); }
  finally { busy(btn, false); }
}
function pickMatch(m) {
  $("locMatches").innerHTML = "";
  setSite(m.lat, m.lon, m.address + " ·");
  map.setView([m.lat, m.lon], 15);
  findStorms();
}
$("btnLocate").onclick = locate;
$("locInput").addEventListener("keydown", (e) => { if (e.key === "Enter") locate(); });

// ------------------------------------------------------------------ site overview
async function findStorms(opts = {}) {
  if (!state.site) return;
  const btn = $("btnSite");
  if (!opts.silent) busy(btn, true);
  try {
    const d = await api("/api/site", { method: "POST", body: JSON.stringify({ ...state.site, dry_gap_h: +$("dryGap").value || 6 }) });
    state.siteInfo = d;
    renderSite(d, opts);
    if (!opts.silent) {
      hint($("siteStatus"), d.events.length ? "" : "No storms at the primary gauge in the archive.");
      if (d.needs_refresh.length) refreshGauges(d.needs_refresh);
    }
  } catch (e) { hint($("siteStatus"), e.message, true); }
  finally { if (!opts.silent) busy(btn, false); }
}
$("btnSite").onclick = () => findStorms();

function freshText(g) {
  if (state.refreshing.has(g.id)) return `<span class="spinner"></span> updating`;
  const f = g.fresh || {};
  if (f.missing) return "not archived";
  if (f.pending_rain) return "new rain pending";
  return ago(f.last_pull_utc);
}

function renderSite(d, opts = {}) {
  const prevPrimary = opts.keepSelection ? selectedGaugeIds()[0] : null;
  const prevChecked = opts.keepSelection ? new Set(selectedGaugeIds()) : null;
  $("siteWarnings").innerHTML = d.warnings.map((w) => note("warn", w)).join("");
  const primaryId = prevPrimary && d.gauges.some((g) => g.id === prevPrimary && g.ok) ? prevPrimary : d.primary_id;

  let gh = `<div class="sublabel"><span class="kicker">Nearest gauges</span><span class="kicker">cite · compare</span></div><div class="rows">`;
  d.gauges.forEach((g) => {
    const bucket = g.bucket_in ? (g.bucket_in > 0.02 ? "1 mm bucket" : "0.01 in bucket") : "";
    const disabled = !g.ok && !(g.fresh && g.fresh.missing);
    const checked = prevChecked ? prevChecked.has(g.id) : g.ok;
    gh += `<label class="row g-row${g.ok ? "" : " off"}">
      <span class="ctrls"><input type="radio" name="primary" value="${esc(g.id)}" ${g.id === primaryId ? "checked" : ""} ${g.ok ? "" : "disabled"} aria-label="Cite this gauge">
      <input type="checkbox" class="cmp" value="${esc(g.id)}" ${checked && !disabled ? "checked" : ""} ${disabled ? "disabled" : ""} aria-label="Compare"></span>
      <span><div class="t1">${esc(shortName(g.name))}</div><div class="t2">${fmt(g.distance_mi, 1)} mi${bucket ? " · " + bucket : ""}${disabled ? " · offline" : ""}</div></span>
      <span class="fresh" data-fresh="${esc(g.id)}">${freshText(g)}</span></label>`;
  });
  $("gaugeList").innerHTML = gh + `</div>`;
  $("gaugeList").querySelectorAll("input").forEach((i) => i.addEventListener("change", (e) => {
    if (e.target.name === "primary") { const cb = $("gaugeList").querySelector(`input.cmp[value="${e.target.value}"]`); if (cb) cb.checked = true; }
    styleMarkers(); drawLinks();
  }));

  const el = $("eventList");
  const maxD = Math.max(0.01, ...d.events.map((e) => e.depth_in));
  let eh = `<div class="sublabel"><span class="kicker">Storms at ${esc(shortName((d.gauges.find((g) => g.id === primaryId) || {}).name || "primary gauge"))}</span><span class="kicker">${d.events.length}</span></div>`;
  if (!d.events.length) eh += `<p class="hint">No storms found. Set a custom window in step 03.</p>`;
  else {
    eh += `<div class="rows">`;
    d.events.forEach((ev, i) => {
      const p = dparts(ev.start);
      const sameDay = dparts(ev.start).key === dparts(ev.end).key;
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
    const pick = () => selectEvent(d.events[+it.dataset.ev], it);
    it.onclick = pick;
    it.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); } };
  });
  $("stepAnalyze").classList.remove("hidden");
  let idx = 0;
  if (opts.keepSelection && state.event) {
    const j = d.events.findIndex((e) => e.start_input === state.event.start_input);
    idx = j >= 0 ? j : -1;
  }
  if (idx >= 0 && d.events.length) selectEvent(d.events[idx], el.querySelector(`.row[data-ev="${idx}"]`));
  styleMarkers();
  drawLinks(!opts.keepSelection);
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
function selectEvent(ev, el) {
  document.querySelectorAll("#eventList .row").forEach((x) => x.classList.remove("sel"));
  if (el) el.classList.add("sel");
  state.event = ev;
  $("evStart").value = ev.start_input;
  $("evEnd").value = ev.end_input;
}
function selectedGaugeIds() {
  const p = document.querySelector("input[name=primary]:checked");
  const cmp = [...document.querySelectorAll("input.cmp:checked")].map((c) => c.value);
  return p ? [p.value, ...cmp.filter((x) => x !== p.value)] : cmp;
}

// ------------------------------------------------------------------ progressive refresh
async function refreshGauges(ids) {
  ids = ids.filter((id) => !state.refreshing.has(id));
  if (!ids.length) return;
  ids.forEach((id) => state.refreshing.add(id));
  updateFreshUI();
  try {
    const r = await api("/api/refresh", { method: "POST", body: JSON.stringify({ gauge_ids: ids }) });
    if (r.manual_import_needed.length) renderManualImport(r.manual_import_needed);
    const failed = r.results.filter((x) => !x.ok);
    if (failed.length) hint($("siteStatus"), `DPW refresh failed for ${failed.length} gauge(s); showing archived data.`, true);
  } catch (e) { hint($("siteStatus"), "Refresh failed: " + e.message, true); }
  ids.forEach((id) => state.refreshing.delete(id));
  await findStorms({ silent: true, keepSelection: true });
  if (state.result && state.lastAnalyzeReq && state.result.mode === "live") analyzeEvent({ silent: true });
  updateFreshUI();
  pollStatus();
}
function updateFreshUI() {
  if (state.siteInfo) state.siteInfo.gauges.forEach((g) => {
    const el = document.querySelector(`[data-fresh="${g.id}"]`);
    if (el) el.innerHTML = freshText(g);
  });
  const f = $("barFresh");
  if (f) f.innerHTML = barFresh(state.result);
}
function renderManualImport(ids) {
  const box = $("manualImport");
  box.innerHTML = note("error", `DPW blocked automated access for ${ids.length} gauge(s). Open each on the DPW site, use “Export to Excel”, and upload the file.`);
  ids.forEach((id) => {
    const div = document.createElement("div");
    div.className = "upload";
    div.innerHTML = `Gauge ${esc(id)} · <a href="https://dpw.lacounty.gov/wrd/rainfall/Home/ViewDuration?id=${encodeURIComponent(id)}&duration=100" target="_blank" rel="noopener">open on DPW</a> · <input type="file" accept=".xlsx,.xls,.csv">`;
    div.querySelector("input").onchange = async (e) => {
      const f = e.target.files[0]; if (!f) return;
      const fd = new FormData(); fd.append("file", f);
      const r = await fetch(`/api/import/${encodeURIComponent(id)}`, { method: "POST", body: fd });
      const j = await r.json();
      div.append(r.ok ? ` ✓ ${j.rows} rows imported` : ` × ${j.detail}`);
    };
    box.appendChild(div);
  });
}

// ------------------------------------------------------------------ analyze
async function analyzeEvent(opts = {}) {
  const ids = selectedGaugeIds();
  const s = $("evStart").value, e = $("evEnd").value;
  if (!ids.length) { hint($("stormStatus"), "Select at least one gauge.", true); return; }
  if (!s || !e) { hint($("stormStatus"), "Set the start and end.", true); return; }
  const btn = $("btnAnalyze");
  if (!opts.silent) busy(btn, true);
  const req = { ...state.site, event_start: s, event_end: e, gauge_ids: ids, label: $("label").value, dry_gap_h: +$("dryGap").value || 6 };
  state.lastAnalyzeReq = req;
  try {
    const d = await api("/api/analyze", { method: "POST", body: JSON.stringify(req) });
    renderResults(d, opts);
    const stale = d.needs_refresh.filter((id) => !state.refreshing.has(id));
    if (!opts.silent && stale.length) refreshGauges(stale);
  } catch (err) { $("results").innerHTML = note("error", err.message); }
  finally { if (!opts.silent) busy(btn, false); }
}
$("btnAnalyze").onclick = () => analyzeEvent();

// ------------------------------------------------------------------ results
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

/** Log-scale recurrence-interval meter (0.5 to 200 yr) with a marker; a band shows a lump range. */
function riMeter(d) {
  if (!d || !d.ri) return "";
  const W = 200, lo = Math.log(0.5), hi = Math.log(200);
  const x = (t) => Math.max(0, Math.min(W, (W * (Math.log(Math.max(t, 0.5)) - lo)) / (hi - lo)));
  const v = rank(d.ri), vx = x(v);
  const ticks = [1, 2, 5, 10, 25, 100];
  let band = "";
  if (d.has_range && d.ri_excl) {
    const a = x(rank(d.ri_excl));
    band = `<rect x="${Math.min(a, vx)}" y="5" width="${Math.abs(vx - a)}" height="6" rx="3" fill="${C.accent}" opacity=".22"/>`;
  }
  return `<svg class="meter" viewBox="0 0 ${W} 26" preserveAspectRatio="none" role="img" aria-label="Recurrence interval scale: ${esc(d.ri.label)}">
    <line x1="0" y1="8" x2="${W}" y2="8" stroke="${C.rule}" stroke-width="2"/>
    <line x1="0" y1="8" x2="${vx}" y2="8" stroke="${C.accent}" stroke-width="2.5"/>${band}
    ${ticks.map((t) => `<line x1="${x(t)}" y1="5" x2="${x(t)}" y2="11" stroke="#c4cad2" stroke-width="1"/><text x="${x(t)}" y="23" font-size="8.5" text-anchor="middle" fill="${C.muted}" font-family="Inter, sans-serif">${t}</text>`).join("")}
    <circle cx="${vx}" cy="8" r="4.5" fill="${C.accent}" stroke="#fff" stroke-width="2"/></svg>`;
}
function barFresh(d) {
  if (!d) return "";
  if (d.mode === "snapshot") return `Saved snapshot · data from ${tlabel(d.analyzed_at)}`;
  if ((d.gauges || []).some((g) => state.refreshing.has(g.id))) return `<span class="spinner"></span> Updating from DPW…`;
  const ages = (d.gauges || []).map((g) => g.fresh && g.fresh.last_pull_utc).filter(Boolean).sort();
  return ages.length ? `Data updated ${ago(ages[0])}` : "";
}
function headline(w, wd) {
  const ri = w.ri, rx = w.ri_excl;
  if (ri.label === "< 1-yr") return `Below a <em>1-year</em> storm`;
  if (ri.label.startsWith(">")) return `Rarer than a <em>1,000-year</em> storm`;
  if (wd && wd.has_range && rx && rx.label !== ri.label) {
    const a = rx.value != null ? niceT(rx.value) : "<1";
    return `≈ <em>${a}–${niceT(ri.value)}</em>-year storm`;
  }
  return `≈ <em>${niceT(ri.value)}</em>-year storm`;
}
function deck(d, h, wd) {
  const w = h.worst, g = shortName(h.gauge_name);
  const durWord = { "15-min": "15-minute", "60-min": "1-hour", "3-hr": "3-hour", "6-hr": "6-hour", "24-hr": "24-hour" }[w.duration] || w.duration;
  if (w.ri.label === "< 1-yr") {
    return `No duration reached the NOAA 1-year depth. The closest was the <b>${durWord}</b> total, ${esc(w.ri.pct_1yr)}% of the 1-year depth. The storm dropped <b>${fmt(h.event_total_in)} in</b> over ${fmt(d.event.duration_h, 1)} h at ${esc(g)}, ${fmt(h.distance_mi, 1)} mi from the site.`;
  }
  return `The most severe part was the <b>${durWord}</b> burst starting ${esc(tlabel(wd.window_start))}: <b>${rangeText(wd, "depth_in")}</b> (${fmt(wd.intensity_inhr)} in/hr), a ${esc(riRange(wd))} event relative to NOAA Atlas 14. Storm total <b>${fmt(h.event_total_in)} in</b> over ${fmt(d.event.duration_h, 1)} h at ${esc(g)}, ${fmt(h.distance_mi, 1)} mi from the site.`;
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
function secHead(n, title, dek) {
  return `<div class="sec-head"><span class="n">${n}</span><h3>${esc(title)}</h3></div>${dek ? `<p class="dek">${dek}</p>` : ""}`;
}

function renderResults(d, opts = {}) {
  const scrollTop = $("mainpane").scrollTop;
  state.result = d;
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  const h = d.headline;
  const prim = d.gauges.find((g) => g.durations && g.durations.length);
  let html = `<div class="bar">
    <span class="ev">${esc(evRange(d.event.start, d.event.end))}</span><span class="sep"></span>
    <span>${h ? esc(shortName(h.gauge_name)) : "No data"}</span>
    ${d.label ? `<span class="sep"></span><span>${esc(d.label)}</span>` : ""}
    <span class="grow"></span><span class="fresh" id="barFresh">${barFresh(d)}</span>
    ${d.mode === "live" ? `<button class="btn btn-sm" id="btnRefreshNow" type="button" title="Pull the latest records for these gauges from DPW (~30–40 s)">Refresh data</button>` : ""}
  </div>`;
  if (d.mode === "snapshot") html += `<div class="banner" style="background:var(--accent-tint);color:var(--accent-deep)">Recomputed offline from saved snapshot <b style="color:inherit">${esc(d.snapshot)}</b>.</div>`;
  if (h && h.ongoing) html += `<div class="banner"><b>Provisional</b> — this storm may still be in progress or data may still be arriving. Re-run after it ends.</div>`;
  if (!h) {
    html += `<div class="notes-box">${note("error", "No selected gauge has data for this window.")}${d.gauges.filter((g) => g.error).map((g) => note("warn", `${shortName(g.name)}: ${g.error}`)).join("")}</div>`;
    $("results").innerHTML = html;
    return;
  }
  const w = h.worst;
  const wd = prim.durations.find((x) => x.duration === w.duration);
  const dateKick = dparts(d.event.start).key === dparts(d.event.end).key
    ? new Date(d.event.start).toLocaleDateString("en-US", { timeZone: TZ, month: "long", day: "numeric", year: "numeric" })
    : `${new Date(d.event.start).toLocaleDateString("en-US", { timeZone: TZ, month: "short", day: "numeric" })} – ${new Date(d.event.end).toLocaleDateString("en-US", { timeZone: TZ, month: "short", day: "numeric", year: "numeric" })}`;
  html += `<div class="hero fade-in">
      <div><div class="kicker">${esc(dateKick)} · ${esc(shortName(h.gauge_name))} · ${fmt(h.distance_mi, 1)} mi from site</div>
        <h1>${headline(w, wd)}</h1><p class="deck">${deck(d, h, wd)}</p></div>
      <div>${sparkline(prim.hyetograph)}</div>
    </div>
    <div class="stats fade-in">
      ${stat("Peak 15-min intensity", `${fmt(h.peak15.intensity_inhr)}<small>in/hr</small>`, h.peak15, `${rangeText(h.peak15, "depth_in")} in 15 min`)}
      ${stat("Peak 1-hour", `${rangeText(h.peak60, "depth_in", "")}<small>in</small>`, h.peak60, `from ${esc(tlabel(h.peak60.window_start))}`)}
      ${stat("Max 24-hour", `${rangeText(h.d24, "depth_in", "")}<small>in</small>`, h.d24, `from ${esc(tlabel(h.d24.window_start))}`)}
      ${stat("Storm total", `${h.event_total_excl_in !== h.event_total_in ? fmt(h.event_total_excl_in) + "–" : ""}${fmt(h.event_total_in)}<small>in</small>`, null, `over ${fmt(d.event.duration_h, 1)} h`)}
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
  const notes = [...d.site_warnings.map((m) => note("warn", m)), ...d.outages.map((m) => note("info", m)),
    ...prim.flags.map((f) => note(f.level, f.msg)), ...prim.notes.map((n) => note("info", n))];
  html += `<section class="sec">${secHead("04", "Data quality", "Automated checks on the cited gauge's record for this window.")}
    <div class="notes-box">${notes.length ? notes.join("") : note("info", "No issues detected.")}</div></section>`;
  html += `<section class="sec">${secHead("05", "Details", "Per-gauge duration tables and the NOAA frequency tables used.")}`;
  d.gauges.forEach((g, i) => (html += gaugeDetail(g, i === 0)));
  html += pfdsFold("NOAA Atlas 14 at the project site", d.site.pfds, d.site.pfds_error, "frequency depths at the site itself, for context");
  html += `</section>`;
  html += `<footer class="colophon">
      <div><b>${d.snapshot ? "Saved analysis" : "Source"}</b><br>${d.snapshot ? `${esc(d.snapshot)}<br><a href="/api/snapshots/${encodeURIComponent(d.snapshot)}/zip">Download raw data (.zip)</a><br>` : ""}${esc(d.noaa_version || "NOAA Atlas 14")} · partial-duration series<br>Analyzed ${esc(tlabel(d.analyzed_at))}</div>
      <div><b>Limitations</b><br>${esc(d.disclaimer)}</div></footer>`;
  $("results").innerHTML = html;
  if ($("btnRefreshNow")) $("btnRefreshNow").onclick = () => refreshGauges(d.gauges.map((g) => g.id));
  drawCharts(prim);
  if (opts.silent) $("mainpane").scrollTop = scrollTop;
  else $("results").scrollIntoView({ behavior: "smooth", block: "start" });
}

function comparisonTable(d) {
  const gs = d.gauges.filter((g) => g.durations && g.durations.length);
  if (gs.length < 2) return "";
  let t = `<section class="sec">${secHead("03", "Nearby gauges", "The same window at each selected gauge: maximum depth (in) and recurrence interval. The spread shows how representative the cited gauge is.")}<div class="tablewrap"><table><thead><tr><th>Duration</th>`;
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
  s += pfdsTable(g.pfds, g.pfds_error, "NOAA Atlas 14 at this gauge");
  return s + `</div></details>`;
}
function pfdsTable(p, err, title) {
  if (err) return note("warn", `${title}: ${err}`);
  if (!p) return "";
  const durs = ["15-min", "60-min", "3-hr", "6-hr", "24-hr"];
  let t = `<div class="sublabel"><span class="kicker">${esc(title)} · depth (in)</span><span class="kicker">${esc(p.series)}</span></div><div class="tablewrap"><table><thead><tr><th>Duration</th>${p.aris.map((a) => `<th>${a}-yr</th>`).join("")}</tr></thead><tbody>`;
  durs.forEach((dn) => { const r = p.depth_in[dn]; if (r) t += `<tr><td class="strong">${dn}</td>${r.map((v) => `<td>${fmt(v)}</td>`).join("")}</tr>`; });
  return t + `</tbody></table></div>`;
}
function pfdsFold(title, p, err, sub) {
  if (err) return note("warn", `${title}: ${err}`);
  if (!p) return "";
  return `<details class="fold"><summary><span class="t">${esc(title)}</span><span class="m">${esc(sub)}</span></summary><div class="body">${pfdsTable(p, null, p.version)}</div></details>`;
}

// ------------------------------------------------------------------ charts
function baseOpts() {
  Chart.defaults.font.family = "Inter, system-ui, sans-serif";
  Chart.defaults.font.size = 11;
  Chart.defaults.color = C.muted;
  return { maintainAspectRatio: false, animation: { duration: 500, easing: "easeOutQuart" }, interaction: { mode: "index", intersect: false },
    plugins: { legend: { display: false }, tooltip: { backgroundColor: C.ink, padding: 10, cornerRadius: 8, displayColors: false,
      titleFont: { weight: "600" }, bodyFont: { size: 12 } } },
    scales: { x: { grid: { display: false }, border: { color: C.ink }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 5 } },
              y: { grid: { color: C.rule }, border: { display: false }, beginAtZero: true, ticks: { maxTicksLimit: 5 } } } };
}
// draws each return-period curve's label at its right end (direct labeling, no legend)
const endLabels = {
  id: "endLabels",
  afterDatasetsDraw(chart) {
    const { ctx } = chart;
    ctx.save();
    ctx.font = "600 11px Inter, system-ui, sans-serif";
    ctx.textBaseline = "middle";
    const items = [];
    chart.data.datasets.forEach((ds, i) => {
      if (!ds.endLabel || !chart.isDatasetVisible(i)) return;
      const meta = chart.getDatasetMeta(i);
      const pt = meta.data[meta.data.length - 1];
      if (pt) items.push({ text: ds.endLabel, color: ds.borderColor, x: pt.x + 8, y: pt.y });
    });
    // simple collision avoidance: keep labels >= 12 px apart, pushing downward from the top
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
  const ctx2 = $("cMass").getContext("2d");
  const grad = ctx2.createLinearGradient(0, 0, 0, 240);
  grad.addColorStop(0, "rgba(37,106,191,0.22)"); grad.addColorStop(1, "rgba(37,106,191,0)");
  state.charts.push(new Chart(ctx2, { type: "line", data: { labels, datasets: [{ data: hy.map((b) => b.cum_in),
    borderColor: C.accent, borderWidth: 2.25, pointRadius: 0, pointHoverRadius: 4, tension: 0.15, fill: true, backgroundColor: grad }] }, options: o2 }));

  const p = g.pfds;
  if (!p) return;
  const durMin = { "15-min": 15, "60-min": 60, "3-hr": 180, "6-hr": 360, "24-hr": 1440 };
  const show = [1, 2, 5, 10, 25, 50, 100];
  const ds = show.map((T, i) => ({ type: "line", label: `${T}-yr`, endLabel: `${T}-yr`, borderColor: C.ramp[i], borderWidth: T === 100 || T === 10 ? 2 : 1.4,
    pointRadius: 0, pointHitRadius: 6, tension: 0.25,
    data: Object.keys(durMin).filter((k) => p.depth_in[k]).map((k) => ({ x: durMin[k] / 60, y: p.depth_in[k][p.aris.indexOf(T)] })) }));
  ds.push({ type: "line", label: "This storm", showLine: true, borderColor: "rgba(11,18,32,.25)", borderDash: [3, 4], borderWidth: 1,
    data: g.durations.map((x) => ({ x: x.minutes / 60, y: Math.max(x.depth_in, 0.005), lump: x.touches_lump, ri: riRange(x) })),
    pointRadius: 6, pointHoverRadius: 8, pointBackgroundColor: C.ink, pointBorderColor: "#ffffff", pointBorderWidth: 2.5 });
  const o3 = baseOpts();
  o3.layout = { padding: { right: 46, top: 8 } };
  o3.interaction = { mode: "nearest", intersect: false };
  o3.plugins.tooltip.callbacks = { title: () => "", label: (c) => c.dataset.label === "This storm"
    ? `This storm · ${fmtDur(c.raw.x)}: ${c.raw.y.toFixed(2)} in → ${c.raw.ri}${c.raw.lump ? " (range)" : ""}`
    : `NOAA ${c.dataset.label} · ${fmtDur(c.raw.x)}: ${c.raw.y.toFixed(2)} in` };
  o3.scales.x = { type: "logarithmic", min: 0.22, max: 26, grid: { color: C.rule }, border: { color: C.ink }, title: { display: true, text: "Duration", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [0.25, 1, 3, 6, 24].map((v) => ({ value: v })); }, ticks: { autoSkip: false, maxRotation: 0, callback: (v) => fmtDur(v) } };
  o3.scales.y = { type: "logarithmic", grid: { color: C.rule }, border: { display: false }, title: { display: true, text: "Depth (in)", color: C.muted },
    afterBuildTicks: (ax) => { ax.ticks = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20].filter((v) => v >= ax.min && v <= ax.max).map((v) => ({ value: v })); },
    ticks: { autoSkip: false, callback: (v) => String(v) } };
  state.charts.push(new Chart($("cDDF"), { data: { datasets: ds }, options: o3, plugins: [endLabels] }));
}
function fmtDur(h) { return h < 1 ? `${Math.round(h * 60)}-min` : `${h}-hr`; }

// ------------------------------------------------------------------ landing view (live)
function renderIntro() {
  const gs = state.gauges.filter((g) => g.totals);
  const raining = gs.filter((g) => (g.totals.h1 || 0) > 0).length;
  const wet = gs.filter((g) => (g.totals.h24 || 0) > 0).sort((a, b) => b.totals.h24 - a.totals.h24);
  const top = (wet.length ? wet : [...gs].sort((a, b) => (b.season_total_in || 0) - (a.season_total_in || 0))).slice(0, 7);
  const key = wet.length ? "h24" : "season";
  const max = Math.max(0.01, ...top.map((g) => (key === "h24" ? g.totals.h24 : g.season_total_in) || 0));
  $("results").innerHTML = `<div class="intro fade-in">
      <div class="kicker">Storm event lookup · Los Angeles County</div>
      <h1>What storm hit <em>your site?</em></h1>
      <p class="deck">Find the rain gauges nearest a project, pick a storm, and see how rare it was against NOAA Atlas 14, with peak intensity, worst recurrence interval and data-quality checks you can put in front of a client.</p>
      <div class="how">
        <div><div class="n">01</div><h4>Locate</h4><p>Search an address, paste coordinates, or click the map.</p></div>
        <div><div class="n">02</div><h4>Pick a storm</h4><p>Storms at the nearest gauges, each tagged with its worst recurrence interval.</p></div>
        <div><div class="n">03</div><h4>Analyze</h4><p>Peak 15-min to 24-hr depths vs NOAA, plus a countywide storm map.</p></div>
      </div>
      <div class="now">
        <div class="sec-head"><span class="n">Now</span><h3>${wet.length ? "Rain in the last 24 hours" : "Wettest gauges this season"}</h3></div>
        <div class="now-grid">
          <div><div class="big">${raining}<small>of ${gs.length} gauges</small></div><p class="hint" style="margin-top:8px">recorded rain in the past hour</p></div>
          <div class="wet">${top.map((g) => {
            const v = (key === "h24" ? g.totals.h24 : g.season_total_in) || 0;
            return `<span class="nm" data-g="${esc(g.id)}" title="Analyze at this gauge">${esc(shortName(g.name))}</span><span class="b"><span style="width:${(100 * v) / max}%"></span></span><span class="v">${fmt(v)}</span>`;
          }).join("")}</div>
        </div>
      </div></div>`;
  $("results").querySelectorAll(".nm").forEach((el) => (el.onclick = () => {
    const g = state.gauges.find((x) => x.id === el.dataset.g);
    setSite(g.lat, g.lon, `At ${shortName(g.name)} ·`);
    map.setView([g.lat, g.lon], 13);
    findStorms();
  }));
}

// ------------------------------------------------------------------ countywide storm map
const RI_BINS = [
  { max: 1, label: "< 1-yr", color: "#e3ebf5" },
  { max: 2, label: "1–2-yr", color: "#a9cbf3" },
  { max: 10, label: "2–10-yr", color: "#4f92e2" },
  { max: 25, label: "10–25-yr", color: "#256abf" },
  { max: 100, label: "25–100-yr", color: "#17488a" },
  { max: Infinity, label: "≥ 100-yr", color: "#0b1220" },
];
const binFor = (r) => RI_BINS.find((b) => r < b.max) || RI_BINS[RI_BINS.length - 1];
async function stormMap() {
  const s = $("evStart").value, e = $("evEnd").value;
  if (!s || !e) { hint($("stormStatus"), "Set the start and end first.", true); return; }
  const btn = $("btnStorm");
  busy(btn, true);
  try {
    const d = await api("/api/stormmap", { method: "POST", body: JSON.stringify({ event_start: s, event_end: e }) });
    state.stormMode = true;
    Object.values(state.markers).forEach((m) => { m._storm = "#c9ced5"; });
    for (const r of d.results) {
      const m = state.markers[r.id];
      if (!m) continue;
      m._storm = binFor(r.worst_rank ?? -1).color;
      m.setTooltipContent(`<b>${esc(shortName(r.name))}</b><br>Total ${fmt(r.total_in)} in<br>Worst <b>${esc(r.worst_label)}</b> · ${esc(r.worst_duration)}${r.has_range ? `<br>Without delayed data: ${esc(r.worst_excl_label)}` : ""}${r.flags.length ? `<br><span style="color:#a8670f">${r.flags.length} data-quality flag(s)</span>` : ""}`);
    }
    styleMarkers();
    showLegend();
    const top = [...d.results].sort((a, b) => b.worst_rank - a.worst_rank)[0];
    hint($("stormStatus"), `${d.results.length} of ${d.total} gauges mapped.${top ? ` Most severe: ${shortName(top.name)}, ${top.worst_label} (${top.worst_duration}).` : ""}`);
    map.fitBounds(L.latLngBounds(d.results.map((r) => [r.lat, r.lon])).pad(0.05));
  } catch (err) { hint($("stormStatus"), err.message, true); }
  finally { busy(btn, false); }
}
function showLegend() {
  const el = $("legend");
  el.innerHTML = `<button class="x" type="button" aria-label="Clear storm map">×</button><div class="kicker">Worst recurrence interval</div>` +
    RI_BINS.map((b) => `<div class="r"><span class="sw" style="background:${b.color}"></span>${b.label}</div>`).join("") +
    `<div class="r"><span class="sw" style="background:#c9ced5"></span>No data</div>`;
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

// ------------------------------------------------------------------ saved analyses
$("btnSnapshots").onclick = async () => {
  const dlg = $("snapDialog");
  $("snapList").innerHTML = `<p class="hint">Loading…</p>`;
  dlg.showModal();
  try {
    const d = await api("/api/snapshots");
    if (!d.snapshots.length) { $("snapList").innerHTML = `<p class="hint">No saved analyses yet.</p>`; return; }
    const list = document.createElement("div");
    list.className = "rows";
    list.style.marginTop = "12px";
    d.snapshots.forEach((s) => {
      const it = document.createElement("div");
      const p = dparts(s.event_start);
      it.className = "row e-row";
      it.tabIndex = 0;
      it.innerHTML = `<div class="e-date"><div class="d">${p.day}</div><div class="m">${p.mon}</div></div>
        <div><div class="t1">${esc(s.label || "Untitled analysis")}</div><div class="t2">${esc(evRange(s.event_start, s.event_end))} · ${fmt(s.lat, 4)}, ${fmt(s.lon, 4)}</div></div>
        <span class="t2">${esc(s.name.slice(0, 8))}</span>`;
      it.onclick = async () => {
        dlg.close();
        try {
          const r = await api(`/api/snapshots/${encodeURIComponent(s.name)}`);
          setSite(s.lat, s.lon, "Snapshot site ·");
          map.setView([s.lat, s.lon], 13);
          renderResults(r);
        } catch (e) { $("results").innerHTML = note("error", e.message); }
      };
      list.appendChild(it);
    });
    $("snapList").innerHTML = "";
    $("snapList").appendChild(list);
  } catch (e) { $("snapList").innerHTML = note("error", e.message); }
};

loadGauges();
pollStatus();

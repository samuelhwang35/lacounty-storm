/* NWS Los Angeles (LOX) Area Forecast Discussion, in NWS's own words: header button + side-panel view.
   Newest version: read live from api.weather.gov. History and fallback: copies saved by the collector (api/afd/).
   Uses helpers from app.js ($, esc, state, getJSON, setSheet…). */
"use strict";

const NWS_API = "https://api.weather.gov/products/";
const NWS_AFD = NWS_API + "types/AFD/locations/LOX";
const NWS_PAGE = "https://forecast.weather.gov/product.php?site=LOX&issuedby=LOX&product=AFD&format=CI&version=1&glossary=1";
const AFD_CHECK_MS = 10 * 60 * 1000;
const AFD_BEFORE_MS = 72 * 3600e3;

// ------------------------------------------------------------------ parsing (pure functions; tested in tests/test_forecast_js.py)
const AFD_WMO = /^FXUS66 KLOX \d{6}(?: ([A-Z]{3}))?[ \t]*$/m;
const AFD_HEADING = /^\.([A-Z][A-Z0-9 \/&,'-]*?)\s*(?:\(([^)\n]*)\))?\.\.\.(.*)$/;
const AFD_UPDATE = /^\s*\*+\s*UPDATED?\s*\*+\s*$/i;
const AFD_PREVIOUS = /^\s*\*+\s*FROM PREVIOUS DISCUSSION\s*\*+\s*$/i;

// same cleanup and id rule as larain/afd.py, so a live version and its saved copy match
function afdClean(raw) {
  const t = String(raw || "").replace(/\r\n/g, "\n").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
  const at = t.search(AFD_WMO);
  return at < 0 ? "" : t.slice(at).split("\n").map((l) => l.trimEnd()).join("\n").trim() + "\n";
}
function afdId(text, iso) {
  const m = AFD_WMO.exec(text);
  return new Date(iso).toISOString().slice(0, 16).replace(/\D/g, "") + (m && m[1] ? `-${m[1]}` : "");
}
// -> { ok, notices, sections: [{ name, period, stamp, lines }], tail }; ok = the three main headings were found
function parseAfd(text) {
  const out = { ok: false, notices: [], sections: [], tail: [] };
  let cur = null, tail = false;
  for (const line of text.split("\n")) {
    const h = !tail && AFD_HEADING.exec(line);
    if (h) {
      const rest = h[3].trim(), stamp = /^\d{1,2}\/\d{3,4}\s*(?:[AP]M|Z)?\.?$/i.test(rest);
      cur = { name: h[1].trim(), period: h[2] || "", stamp: stamp ? rest.replace(/\.$/, "") : "", lines: stamp || !rest ? [] : [rest] };
      out.sections.push(cur);
    } else if (/^\$\$\s*$/.test(line)) tail = true;
    else if (/^&&\s*$/.test(line)) { if (cur && !tail) cur.lines.push(""); }
    else if (tail) out.tail.push(line);
    else if (cur) cur.lines.push(line);
    else if (/\bupdated?\b/i.test(line) && !/^Area Forecast Discussion/i.test(line)) out.notices.push(line.trim());   // e.g. UPDATED AVIATION SECTION
  }
  out.ok = ["SYNOPSIS", "SHORT TERM", "LONG TERM"].every((n) => out.sections.some((s) => s.name === n));
  return out;
}
// NWS hard-wraps at about 66 characters: rejoin wrapped lines so text fits any screen; keep deliberate line breaks and tables
function afdParagraphs(lines) {
  return lines.join("\n").split(/\n\s*\n/).filter((p) => p.trim()).map((p) => {
    const ls = p.split("\n").filter((l) => l.trim());
    if (ls.some((l) => /\S {3,}\S/.test(l))) return `<pre class="afd-pre">${esc(ls.join("\n"))}</pre>`;
    let s = esc(ls[0].trim());
    for (let i = 1; i < ls.length; i++) {
      const wrapped = !/\(See \w+\)\.$/.test(ls[i - 1].trimEnd()) && ls[i - 1].trimEnd().length + 1 + ls[i].trim().split(/\s/)[0].length > 60;
      s += (wrapped ? " " : "<br>") + esc(ls[i].trim());
    }
    return `<p>${s}</p>`;
  }).join("");
}
// text between NWS's ***UPDATE*** and ***From Previous Discussion*** (or the section's end) is highlighted
function afdBody(lines) {
  let html = "", buf = [], upd = null;
  const flush = () => {
    const body = afdParagraphs(buf);
    html += upd ? `<div class="afd-update"><b>${esc(upd)}</b>${body}</div>` : body;
    buf = []; upd = null;
  };
  for (const l of lines) {
    if (AFD_UPDATE.test(l)) { flush(); upd = l.trim(); }
    else if (AFD_PREVIOUS.test(l)) { flush(); html += `<p class="afd-prev">${esc(l.trim())}</p>`; }
    else buf.push(l);
  }
  flush();
  return html;
}
const afdHasUpdate = (s) => s.lines.some((l) => AFD_UPDATE.test(l));
const afdTitle = (n) => (n.startsWith("LOX ") ? "LOX watches, warnings, advisories" : n.charAt(0) + n.slice(1).toLowerCase());
function afdHTML(text) {
  const d = parseAfd(text);
  if (!d.ok) return `<div class="afd-text">${note("info", "The section headings weren't recognized, so this is the full text.")}<pre class="afd-pre">${esc(text)}</pre></div>`;
  const meta = (s) => [s.period, s.stamp].filter(Boolean).join(" · ");
  const fold = (s) => `<details class="fold" data-k="${esc(s.name)}"><summary><span class="t">${esc(afdTitle(s.name))}</span>${afdHasUpdate(s) ? '<span class="chip upd">Update</span>' : ""}<span class="m">${esc(meta(s))}</span></summary><div class="body">${afdBody(s.lines)}</div></details>`;
  const main = d.sections.filter((s) => s.name === "SHORT TERM" || s.name === "LONG TERM");
  const syn = d.sections.filter((s) => s.name === "SYNOPSIS");
  const rest = d.sections.filter((s) => !main.includes(s) && !syn.includes(s));
  if (d.tail.some((l) => l.trim())) rest.push({ name: "FORECASTERS AND LINKS", period: "", stamp: "", lines: d.tail });
  return `<div class="afd-text">${d.notices.map((n) => `<div class="afd-update"><b>${esc(n)}</b></div>`).join("")}
    ${syn.map((s) => `<section class="afd-syn"><h3>Synopsis${afdHasUpdate(s) ? ' <span class="chip upd">Update</span>' : ""} <span class="m">${esc(meta(s))}</span></h3>${afdBody(s.lines)}</section>`).join("")}
    ${main.map(fold).join("")}
    <h4 class="kicker afd-more">More from this discussion</h4>${rest.map(fold).join("")}</div>`;
}
// versions issued from 72 h before the storm starts until it ends (until now while it is still raining)
function afdForStorm(list, start, end, live, now = Date.now()) {
  const a = new Date(start).getTime() - AFD_BEFORE_MS, b = live ? now : new Date(end).getTime();
  return list.filter((v) => { const t = new Date(v.t).getTime(); return t >= a && t <= b; });
}
function afdTime(iso, now = Date.now()) {
  const d = new Date(iso), day = (x) => new Date(x).toLocaleDateString("en-US", { timeZone: TZ });
  return d.toLocaleString("en-US", { timeZone: TZ, ...(day(d) === day(now) ? {} : { month: "short", day: "numeric" }), hour: "numeric", minute: "2-digit", timeZoneName: "short" });
}
const afdLong = (iso) => new Date(iso).toLocaleString("en-US", { timeZone: TZ, weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" });

// ------------------------------------------------------------------ data
const fc = { latest: null, live: false, checked: 0, checking: null, tab: "latest", open: null, back: "landing", token: 0 };
// NWS reads run in an isolated worker (opaque origin), so NWS isn't told which site or page is asking
function nwsJSON(url) {
  return new Promise((ok, fail) => {
    const src = `onmessage=async(e)=>{try{const r=await fetch(e.data,{credentials:"omit",referrerPolicy:"no-referrer",cache:"no-cache"});if(!r.ok)throw Error("HTTP "+r.status);postMessage({j:await r.json()})}catch(x){postMessage({e:String(x)})}}`;
    const w = new Worker("data:text/javascript," + encodeURIComponent(src));
    const done = (f, v) => { clearTimeout(timer); w.terminate(); f(v); };
    const timer = setTimeout(() => done(fail, new Error("NWS timed out")), 15000);
    w.onmessage = (e) => (e.data.j ? done(ok, e.data.j) : done(fail, new Error(e.data.e)));
    w.onerror = () => done(fail, new Error("NWS request failed"));
    w.postMessage(url);
  });
}
const afdIndex = () => getJSON("afd/index.json").catch(() => []);
const afdSaved = async (v) => {
  const r = await fetch(`${API}afd/${v.id}.txt`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.text();
};
const afdFromNws = (p) => {
  const text = afdClean(p.productText);
  if (!text || !p.issuanceTime) throw new Error("Unexpected NWS response");
  return { id: afdId(text, p.issuanceTime), t: p.issuanceTime, text };
};
async function afdVersionText(v) { return v.text || (v.nws ? afdFromNws(await nwsJSON(NWS_API + v.nws)).text : afdSaved(v)); }
function checkForecast() {
  if (!fc.checking) fc.checking = runCheck().finally(() => (fc.checking = null));
  return fc.checking;
}
async function runCheck() {
  const before = fc.latest && fc.latest.id, wasLive = fc.live;
  try {
    fc.latest = afdFromNws(await nwsJSON(NWS_AFD + "/latest"));
    fc.live = true;
  } catch (e) {
    console.warn("NWS discussion unavailable:", e.message);
    fc.live = false;
    const saved = (await afdIndex())[0];
    if (saved && (!fc.latest || saved.t > new Date(fc.latest.t).toISOString())) {
      try { fc.latest = { ...saved, text: await afdSaved(saved) }; } catch { /* keep what we have */ }
    }
  }
  fc.checked = Date.now();
  renderForecastButton();
  if (state.view !== "forecast") return;
  if (fc.tab === "storm") { if (!fc.open) await renderForecast(); }
  else if (!fc.latest || fc.latest.id !== before || fc.live !== wasLive) await renderForecast();
}
// versions NWS has issued that the collector hasn't published yet (only needed while a storm is under way)
async function afdNewer(saved) {
  try {
    const have = new Set(saved.map((v) => v.id.slice(0, 12)));
    return (await nwsJSON(NWS_AFD))["@graph"].map((p) => ({ id: afdId("", p.issuanceTime), t: p.issuanceTime, nws: p.id })).filter((v) => !have.has(v.id));
  } catch { return []; }
}

// ------------------------------------------------------------------ header button
const seenAfd = () => { try { return localStorage.getItem("afdSeen"); } catch { return fc.seen; } };
function renderForecastButton() {
  const b = $("btnForecast"), v = fc.latest, isNew = !!v && seenAfd() !== v.id;
  if (!b) return;
  $("fcTime").textContent = v ? afdTime(v.t) : "";
  $("fcDot").hidden = !isNew;
  b.setAttribute("aria-label", `NWS forecast discussion${v ? `, issued ${afdLong(v.t)}` : ""}${isNew ? ", new" : ""}`);
}
function markForecastSeen() {
  if (state.view !== "forecast" || fc.tab !== "latest" || !fc.latest || document.hidden || $("sheet").dataset.state !== "full") return;
  fc.seen = fc.latest.id;
  try { localStorage.setItem("afdSeen", fc.latest.id); } catch { /* private mode: this visit only */ }
  renderForecastButton();
}

// ------------------------------------------------------------------ side-panel view
async function showForecast() {
  if (state.view !== "forecast") fc.back = state.view === "stream" ? "stream" : state.site ? "site" : "landing";
  state.view = "forecast";
  state.reqId++;                                    // an analysis still loading must not draw over this
  fc.tab = "latest";
  fc.open = null;
  styleStreams();
  setSheet("full");
  await renderForecast(true);
  if (!fc.latest) await checkForecast();
}
function leaveForecast() {
  fc.token++;
  if (fc.back === "stream" && state.smap[state.streamId]) {
    const back = state.streamBack;
    showStream(state.streamId).then(() => (state.streamBack = back));
  } else if (state.site) {
    state.view = "site";
    if (state.result && state.result.storm === state.stormId) { renderResults(state.result, state.result); styleStreams(); return; }
    $("results").innerHTML = `<p class="hint" style="font-size:14px">Finding the latest storm at this location…</p>`;
    loadSiteStorms(null, ++state.reqId);
  } else showLanding();
}
const nwsLink = (label) => `<a href="${NWS_PAGE}" target="_blank" rel="noopener">${label}</a>`;
async function renderForecast(top = false) {
  const token = ++fc.token, body = $("sheetBody"), scroll = body.scrollTop;
  const openFolds = top ? [] : [...document.querySelectorAll("#results details[open][data-k]")].map((d) => d.dataset.k);
  let html = "", versions = [];
  if (fc.tab === "latest") html = latestHTML();
  else {
    const s = state.summary || state.storms[0];
    if (s) {
      const saved = await afdIndex(), live = isLive(s.end);
      versions = afdForStorm([...(live ? await afdNewer(saved) : []), ...saved], s.start, s.end, live).sort((a, b) => new Date(b.t) - new Date(a.t));
    }
    html = fc.open ? await versionHTML(versions) : stormHTML(s, versions);
  }
  if (token !== fc.token || state.view !== "forecast") return;
  setPeek(`<span class="peek-k">NWS forecast discussion</span><span class="peek-h">Los Angeles</span><span class="peek-s">${fc.latest ? `Issued ${esc(afdLong(fc.latest.t))}` : ""}</span>`);
  const tab = (k, l) => `<button type="button" role="radio" aria-checked="${fc.tab === k}" data-tab="${k}">${l}</button>`;
  $("results").innerHTML = `<div class="bar"><button class="btn btn-sm" id="fcBack" type="button">← Back</button>
    <div class="seg fc-seg" role="radiogroup" aria-label="Forecast view">${tab("latest", "Latest")}${tab("storm", "This storm")}</div><span class="grow"></span>${nwsLink('<span class="fc-open">Open at </span>NWS ↗')}</div>
    ${html}<footer class="foot">Text by the National Weather Service, Los Angeles/Oxnard · past versions from Iowa State University's archive and this site's collector</footer>`;
  openFolds.forEach((k) => { const d = document.querySelector(`#results details[data-k="${CSS.escape(k)}"]`); if (d) d.open = true; });
  body.scrollTop = top ? 0 : scroll;
  $("fcBack").onclick = leaveForecast;
  $("results").querySelectorAll("[data-tab]").forEach((b) => (b.onclick = () => { fc.tab = b.dataset.tab; fc.open = null; renderForecast(true); }));
  $("results").querySelectorAll("[data-v]").forEach((b) => (b.onclick = () => { fc.open = b.dataset.v || null; renderForecast(true); }));
  markForecastSeen();
}
function latestHTML() {
  const v = fc.latest;
  if (!v) return fc.checked ? `<div class="notes-box">${note("error", "NWS couldn't be reached and there is no saved copy yet.")}</div><p>${nwsLink("Read it at NWS")}</p>` : `<p class="hint">Loading the latest discussion…</p>`;
  const stale = fc.live ? "" : `<div class="banner fc-stale"><div><b>May be out of date.</b> NWS couldn't be reached. This is the last saved copy, issued ${esc(afdLong(v.t))}. ${nwsLink("Check NWS")}</div></div>`;
  return `${stale}<h1 class="fc-h">Issued ${esc(afdLong(v.t))}</h1>${afdHTML(v.text)}`;
}
function stormHTML(s, versions) {
  if (!s) return note("info", "No storms in the archive yet.");
  const start = new Date(s.start).getTime(), end = new Date(s.end).getTime();
  const when = (t) => (t < start ? `${Math.max(1, Math.round((start - t) / 3600e3))} h before rain` : t <= end ? "during the storm" : "since the last rain");
  return `<h1 class="fc-h">Storm of ${esc(dateRange(s.start, s.end))}</h1>
    <p class="aep-line">${versions.length} version${versions.length === 1 ? "" : "s"}, from 72 hours before the rain ${isLive(s.end) ? "until now" : "until it ended"}</p>
    ${versions.length ? `<div class="fc-list">${versions.map((v) => `<button type="button" data-v="${esc(v.id)}"><b>${esc(afdLong(v.t))}</b><span>${when(new Date(v.t).getTime())}</span></button>`).join("")}</div>` : note("info", "No saved discussions for this storm.")}`;
}
async function versionHTML(versions) {
  const i = versions.findIndex((v) => v.id === fc.open), v = versions[i];
  const nav = `<div class="fc-nav"><button class="btn btn-sm" type="button" data-v="">← All versions</button><span class="grow"></span>
    ${[["Older", versions[i + 1]], ["Newer", i > 0 ? versions[i - 1] : null]].map(([l, x]) => `<button class="btn btn-sm" type="button" ${v && x ? `data-v="${esc(x.id)}"` : "disabled"}>${l}</button>`).join("")}</div>`;
  if (!v) return nav + note("info", "That version is no longer listed for this storm.");
  try { return `${nav}<h1 class="fc-h">Issued ${esc(afdLong(v.t))}</h1>${afdHTML(await afdVersionText(v))}`; }
  catch { return nav + note("error", "This version couldn't be loaded."); }
}

// ------------------------------------------------------------------ start
if ($("btnForecast")) {
  $("btnForecast").onclick = showForecast;
  checkForecast();
  setInterval(checkForecast, AFD_CHECK_MS);
  // browsers pause timers in background tabs: catch up when the page is looked at again
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { if (Date.now() - fc.checked >= AFD_CHECK_MS) checkForecast(); markForecastSeen(); } });
}

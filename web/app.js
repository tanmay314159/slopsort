"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const TYPES = { recipe: "Recipe", places: "Places", itinerary: "Itinerary", event: "Event", watch: "Watchlist", info: "Notes", meme: "Meme", other: "Other" };

async function api(path, options = {}) {
  const resp = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  if (!resp.ok) {
    let detail = resp.statusText;
    try { detail = (await resp.json()).detail || detail; } catch (_) { /* not JSON */ }
    throw new Error(detail);
  }
  return resp.json();
}

function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.remove("show"), 2600);
}

function sourceLink(r) {
  return `<a class="source" href="${esc(r.url)}" target="_blank" rel="noopener">Open reel${r.owner ? ` by @${esc(r.owner)}` : ""}</a>`;
}

/* ---------- routing ---------- */

const loaded = {};
function show(tab) {
  if (!["ask", "map", "events", "recipes", "watch", "notes", "inbox"].includes(tab)) tab = "map";
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = s.id !== `tab-${tab}`; });
  document.querySelectorAll(".holes a").forEach((a) => {
    if (a.dataset.tab === tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  $("#menu-current").textContent = $(`.holes a[data-tab="${tab}"]`).firstChild.textContent.trim();
  setMenu(false);
  const loaders = { ask: async () => {}, map: loadMap, events: loadEvents, recipes: loadRecipes, watch: loadWatch, notes: loadNotes, inbox: loadInbox };
  if (!loaded[tab]) { loaded[tab] = true; loaders[tab]().catch((e) => toast(`Could not load: ${e.message}`)); }
  if (tab === "map" && map) setTimeout(() => map.invalidateSize(), 0);
}
window.addEventListener("hashchange", () => show(location.hash.slice(1)));

// Small screens: the sections open as a menu from the bar instead of a row you have to swipe.
function setMenu(open, focus = false) {
  $("#menu-toggle").setAttribute("aria-expanded", open);
  $("#sections").classList.toggle("open", open);
  if (open && focus) $("#sections a[aria-current]")?.focus();
}
$("#menu-toggle").addEventListener("click", () => setMenu($("#menu-toggle").getAttribute("aria-expanded") !== "true", true));
$("#sections").addEventListener("click", (e) => { if (e.target.closest("a")) setMenu(false); });
document.addEventListener("click", (e) => { if (!e.target.closest(".bar")) setMenu(false); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("#sections").classList.contains("open")) { setMenu(false); $("#menu-toggle").focus(); }
});

async function loadSummary() {
  const s = await api("/api/summary");
  for (const [key, value] of Object.entries({ places: s.places, events: s.events, recipes: s.recipes, watch: s.watch, notes: s.notes, inbox: s.inbox })) {
    document.querySelectorAll(`[data-count="${key}"]`).forEach((el) => { el.textContent = value || ""; });
  }
  const q = $("#queue");
  q.hidden = !s.queue;
  q.textContent = s.queue === 1 ? "1 reel being sorted" : `${s.queue} reels being sorted`;
}

/* ---------- map ---------- */

let map, places = [], markers = new Map(), areaLabels = [];

const FOOD = /caf[eé]|restaurant|bakery|food|bar\b|dhaba|eatery|sweet|tea|coffee|kitchen|bistro|dessert|street/i;
const TOWN = /^(city|town|village|capital|hill station|region|state|district)$/i;
function kindOf(p) {
  if (FOOD.test(p.category || "")) return "food";
  if (TOWN.test(p.category || "") || (p.reel_type === "itinerary" && !p.category)) return "town";
  return "sight";
}
const COLORS = { food: "#ffc900", sight: "#23a094", town: "#ff90e8" };
const areaOf = (p) => p.city || p.region || p.country || "Unknown area";

async function loadMap() {
  places = await api("/api/places");
  if (!map) {
    map = L.map("leaflet-map", { zoomControl: true, worldCopyJump: true });
    // Quiet grey basemap (no API key) so the saved places carry the colour.
    L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}", {
      maxZoom: 16,
      attribution: 'Tiles &copy; Esri, HERE, Garmin, &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    }).addTo(map);
    map.createPane("basemapLabels");  // basemap place names, under our pins
    map.getPane("basemapLabels").style.zIndex = 350;
    map.getPane("basemapLabels").style.pointerEvents = "none";
    L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Reference/MapServer/tile/{z}/{y}/{x}", {
      maxZoom: 16, pane: "basemapLabels",
    }).addTo(map);
    map.on("zoomend", updateLabels);
    $("#f-area").addEventListener("change", drawPlaces);
    $("#f-kind").addEventListener("change", drawPlaces);
  }

  // Places only known to city level all sit on the city centre: fan them out so each stays visible.
  const stacks = {};
  for (const p of places) {
    if (p.lat == null) continue;
    if (p.geo_quality === "exact") { p._lat = p.lat; p._lng = p.lng; continue; }
    // approximate pins circle their city centre (about 450 m apart), leaving the centre itself free
    const key = `${p.lat.toFixed(4)},${p.lng.toFixed(4)}`;
    const i = (stacks[key] = (stacks[key] ?? -1) + 1);
    const angle = i * 2.4, r = 0.004 * Math.sqrt(i + 1);
    p._lat = p.lat + r * Math.sin(angle);
    p._lng = p.lng + r * Math.cos(angle);
    p._dir = Math.cos(angle) < 0 ? "left" : "right";  // label on the side away from the centre
  }

  const areas = [...new Set(places.map(areaOf))].sort();
  const current = $("#f-area").value || new URLSearchParams(location.search).get("area") || "";
  $("#f-area").innerHTML = `<option value="">Everywhere</option>` + areas.map((a) => `<option ${a === current ? "selected" : ""}>${esc(a)}</option>`).join("");
  drawPlaces();
}

function popupHtml(p) {
  const where = [p.city, p.region, p.country].filter(Boolean).join(", ");
  return `<h3>${esc(p.name)}</h3>
    ${p.day ? `<p>Day ${esc(p.day)} of ${esc(p.reel_title || "the trip")}</p>` : ""}
    ${p.note ? `<p>${esc(p.note)}</p>` : ""}
    ${p.price ? `<p>Price: ${esc(p.price)}</p>` : ""}
    ${p.geo_quality !== "exact" ? `<p><em>Exact spot not found. Pinned near ${esc(where || "its area")}.</em></p>` : ""}
    <p>${sourceLink(p)}</p>`;
}

function drawPlaces() {
  const area = $("#f-area").value, kind = $("#f-kind").value;
  const shown = places.filter((p) => (!area || areaOf(p) === area) && (!kind || kindOf(p) === kind));

  markers.forEach((m) => m.remove());
  markers.clear();
  for (const p of shown) {
    if (p.lat == null) continue;
    const exact = p.geo_quality === "exact", kindName = kindOf(p);
    const m = L.circleMarker([p._lat, p._lng], {
      radius: exact ? 7 : 6,
      color: "#000000",
      weight: exact ? 1.5 : 1.5,
      dashArray: exact ? null : "3 3",
      fillColor: exact ? COLORS[kindName] : "#ffffff",
      fillOpacity: 1,
    }).addTo(map);
    m._label = { content: esc(p.name), className: `label${exact ? "" : " approx"}`, dir: p._dir || "right" };
    m._exact = exact;
    m.bindPopup(popupHtml(p), { maxWidth: 280 });
    m.on("click", () => highlight(p.id));
    markers.set(p.id, m);
  }

  // list grouped by area
  const groups = {};
  for (const p of shown) (groups[areaOf(p)] ??= []).push(p);

  // zoomed out: one label per region (coarser than the list's cities), which zooms in when clicked
  const regions = {};
  for (const p of shown) (regions[p.region || p.country || areaOf(p)] ??= []).push(p);
  areaLabels.forEach((t) => t.remove());
  areaLabels = Object.entries(regions).map(([a, ps]) => {
    const located = ps.filter((p) => p._lat != null);
    if (!located.length) return null;
    const lat = located.reduce((s, p) => s + p._lat, 0) / located.length;
    const lng = located.reduce((s, p) => s + p._lng, 0) / located.length;
    const t = L.tooltip({ permanent: true, interactive: true, direction: "right", offset: [10, 0], className: "label area-label" })
      .setLatLng([lat, lng])
      .setContent(`${esc(a)}<small>${ps.length} ${ps.length === 1 ? "place" : "places"}</small>`);
    t._bounds = L.latLngBounds(located.map((p) => [p._lat, p._lng]));
    t._count = ps.length;
    return t;
  }).filter(Boolean);
  $("#place-list").innerHTML = Object.keys(groups).length ? Object.entries(groups).map(([a, ps]) => `
      <div class="area">${esc(a)}<small>${ps.length} ${ps.length === 1 ? "place" : "places"}</small></div>
      ${ps.map((p) => `
        <button type="button" class="place" data-id="${p.id}">
          <i class="pin ${p.geo_quality === "exact" ? kindOf(p) : "approx"}"></i>
          <div><strong>${esc(p.name)}</strong><span>${esc(p.note || p.category || "")}</span></div>
        </button>`).join("")}`).join("")
    : `<p class="empty" style="padding:20px"><strong>No places here yet.</strong>Share a travel or food reel to the bot and its places are pinned on this map.</p>`;

  document.querySelectorAll(".place").forEach((b) => b.addEventListener("click", () => {
    const m = markers.get(Number(b.dataset.id));
    if (m) { map.flyTo(m.getLatLng(), Math.max(map.getZoom(), 14), { duration: 0.6 }); m.openPopup(); }
    highlight(Number(b.dataset.id));
  }));

  const pts = [...markers.values()].map((m) => m.getLatLng());
  if (pts.length) map.fitBounds(L.latLngBounds(pts).pad(0.25), { maxZoom: 13 });
  else map.setView([22.5, 80], 4);
  updateLabels();
}

// Names are written on the map once zoomed in far enough to read them without overlap;
// zoomed out, hovering a pin shows its name.
const LABEL_ZOOM = 12;
function updateLabels() {
  const close = map.getZoom() >= LABEL_ZOOM;
  markers.forEach((m) => {
    m.unbindTooltip();
    const left = m._label.dir === "left";
    m.bindTooltip(m._label.content, { permanent: close, direction: m._label.dir, offset: [left ? -8 : 8, 0], className: m._label.className });
  });
  areaLabels.forEach((t) => {
    if (close) { t.remove(); return; }
    if (!map.hasLayer(t)) {
      t.addTo(map);
      t.getElement().addEventListener("click", () => map.flyToBounds(t._bounds.pad(0.3), { maxZoom: 15, duration: 0.6 }));
    }
  });
  declutter(close ? placeLabels() : areaLabels.map((t) => ({ el: t.getElement(), rank: t._count })));
}

// Exact spots keep their names over approximate ones.
function placeLabels() {
  return [...markers.values()].map((m) => ({ el: m.getTooltip()?.getElement(), rank: m._exact ? 1 : 0 }));
}

// Hide labels that would overlap a more important one; they reappear as you zoom in.
function declutter(labels) {
  const kept = [];
  labels.filter((l) => l.el).sort((a, b) => b.rank - a.rank).forEach(({ el }) => {
    el.style.visibility = "";
    const r = el.getBoundingClientRect();
    const hit = kept.some((k) => r.left < k.right && r.right > k.left && r.top < k.bottom && r.bottom > k.top);
    if (hit) el.style.visibility = "hidden"; else kept.push(r);
  });
}

function highlight(id) {
  document.querySelectorAll(".place").forEach((b) => b.classList.toggle("active", Number(b.dataset.id) === id));
  const el = $(`.place[data-id="${id}"]`);
  if (el) el.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}

/* ---------- events ---------- */

async function loadEvents() {
  const events = await api("/api/events");
  $("#subscribe").href = `webcal://${location.host}/calendar.ics`;
  if (!events.length) {
    $("#event-list").innerHTML = `<div class="empty"><strong>No events yet.</strong>
      Share a reel announcing a concert, movie release or festival and it lands here with a calendar reminder.</div>`;
    return;
  }
  let lastMonth = "";
  $("#event-list").innerHTML = events.map((e) => {
    const d = e.event_date ? new Date(`${e.event_date}T00:00:00`) : null;
    const month = d ? d.toLocaleDateString(undefined, { month: "long", year: "numeric" }) : "Date not announced";
    const heading = month !== lastMonth ? `<h2 class="month">${esc(month)}</h2>` : "";
    lastMonth = month;
    return `${heading}<article class="event">
      <time ${e.event_date ? `datetime="${esc(e.event_date)}"` : ""}>
        <b>${d ? d.getDate() : "?"}</b><span>${d ? d.toLocaleDateString(undefined, { weekday: "short" }) : ""}</span>
      </time>
      <div>
        <h3>${esc(e.title)}</h3>
        ${e.venue || e.event_time ? `<p>${esc([e.event_time, e.venue].filter(Boolean).join(", "))}</p>` : ""}
        ${e.ticket_sale_date ? `<p>Tickets on sale ${esc(new Date(`${e.ticket_sale_date}T00:00:00`).toLocaleDateString(undefined, { day: "numeric", month: "long" }))}</p>` : ""}
        <p>${sourceLink(e)}</p>
      </div>
    </article>`;
  }).join("");
}

/* ---------- recipes + shopping list ---------- */

const shopping = JSON.parse(localStorage.getItem("slopsort.shopping") || "[]");
function saveShopping() { localStorage.setItem("slopsort.shopping", JSON.stringify(shopping)); drawShopping(); }
function drawShopping() {
  $("#shopping").hidden = !shopping.length;
  $("#shopping-list").innerHTML = shopping.map((s, i) => `
    <li><label class="check ${s.done ? "done" : ""}"><input type="checkbox" data-i="${i}" ${s.done ? "checked" : ""}>
      <span>${esc(s.text)} <small class="source">for ${esc(s.recipe)}</small></span></label></li>`).join("");
  document.querySelectorAll("#shopping-list input").forEach((cb) => cb.addEventListener("change", () => {
    shopping[cb.dataset.i].done = cb.checked; saveShopping();
  }));
}
$("#clear-shopping").addEventListener("click", () => { shopping.length = 0; saveShopping(); toast("Shopping list cleared"); });

async function loadRecipes() {
  const recipes = await api("/api/recipes");
  if (!recipes.length) {
    $("#recipe-list").innerHTML = `<div class="empty"><strong>No recipes yet.</strong>Share a cooking reel to the bot and it becomes a recipe here.</div>`;
    return drawShopping();
  }
  $("#recipe-list").innerHTML = recipes.map((r) => `
    <details class="recipe">
      <summary>
        <img src="/thumb/${esc(r.shortcode)}.jpg" alt="" loading="lazy">
        <div><h3>${esc(r.title || "Untitled recipe")}</h3>
          <span class="meta">${r.ingredients.length} ingredients${r.time_minutes ? `, ${esc(r.time_minutes)} min` : ""}</span></div>
        <span class="chev" aria-hidden="true">›</span>
      </summary>
      <div class="body">
        <div><h3>Ingredients</h3><ul>${r.ingredients.map((i) => `<li>${esc(i)}</li>`).join("")}</ul>
          <button type="button" class="button add" data-id="${r.id}">Add to shopping list</button></div>
        <div><h3>Steps</h3>${r.steps.length ? `<ol>${r.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` : `<p class="source">The reel did not spell out the steps.</p>`}
          <p>${sourceLink(r)}</p></div>
      </div>
    </details>`).join("");
  document.querySelectorAll(".recipe .add").forEach((b) => b.addEventListener("click", () => {
    const r = recipes.find((x) => x.id === Number(b.dataset.id));
    const have = new Set(shopping.map((s) => s.text.toLowerCase()));
    const added = r.ingredients.filter((i) => !have.has(i.toLowerCase()));
    added.forEach((text) => shopping.push({ text, recipe: r.title || "recipe", done: false }));
    saveShopping();
    toast(added.length ? `Added ${added.length} to shopping list` : "Already on your shopping list");
  }));
  drawShopping();
}

/* ---------- watchlist ---------- */

const sameAccount = (a, b) => (a || "").replace(/^@/, "").toLowerCase() === (b || "").replace(/^@/, "").toLowerCase();

async function loadWatch() {
  const items = await api("/api/watchlist");
  if (!items.length) {
    $("#watch-list").innerHTML = `<li class="empty"><strong>Nothing to watch yet.</strong>Share a movie or show recommendation reel and it is added here.</li>`;
    return;
  }
  $("#watch-list").innerHTML = items.map((w) => `
    <li class="watch-item ${w.watched ? "watched" : ""}">
      <img src="/thumb/${esc(w.shortcode)}.jpg" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
      <div>
        <p class="tags">${w.kind ? `<span class="tag media">${esc(w.kind)}</span>` : ""}${w.genres.map((g) => `<span class="genre">${esc(g)}</span>`).join("")}</p>
        <h2>${esc(w.title)}${w.year ? ` <span class="year">${esc(w.year)}</span>` : ""}</h2>
        ${w.description ? `<p class="desc">${esc(w.description)}</p>` : ""}
        <p class="source">${w.from_list > 1 ? `One of ${w.from_list} picks. ` : ""}${w.recommended_by && !sameAccount(w.recommended_by, w.owner) ? `Recommended by ${esc(w.recommended_by)}. ` : ""}${sourceLink(w)}</p>
      </div>
      <label class="seen"><input type="checkbox" data-id="${w.id}" ${w.watched ? "checked" : ""}> Watched</label>
    </li>`).join("");
  document.querySelectorAll("#watch-list input").forEach((cb) => cb.addEventListener("change", async () => {
    try {
      await api(`/api/watchlist/${cb.dataset.id}`, { method: "POST", body: JSON.stringify({ watched: cb.checked }) });
      cb.closest(".watch-item").classList.toggle("watched", cb.checked);
      toast(cb.checked ? "Marked as watched" : "Moved back to the watchlist");
      loadSummary();
    } catch (e) { cb.checked = !cb.checked; toast(`Could not save: ${e.message}`); }
  }));
}

/* ---------- notes ---------- */

let notes = [], noteTopic = "";
const topicOf = (n) => (n.topic || "").trim().toLowerCase();

async function loadNotes() {
  notes = await api("/api/notes");
  const label = {};  // lower-case key -> topic as first written ("AI tools")
  notes.forEach((n) => { if (topicOf(n)) label[topicOf(n)] ??= n.topic.trim(); });
  const topics = Object.keys(label).sort();
  $("#note-topics").innerHTML = topics.length > 1
    ? [["", "All"], ...topics.map((t) => [t, label[t]])].map(([value, label]) =>
        `<button type="button" class="topic" data-topic="${esc(value)}" aria-pressed="${value === noteTopic}">${esc(label)}</button>`).join("")
    : "";
  document.querySelectorAll("#note-topics .topic").forEach((b) => b.addEventListener("click", () => {
    noteTopic = b.dataset.topic;
    document.querySelectorAll("#note-topics .topic").forEach((x) => x.setAttribute("aria-pressed", x === b));
    drawNotes();
  }));
  $(".note-tools").hidden = !notes.length;
  drawNotes();
}

function drawNotes() {
  if (!notes.length) {
    $("#note-list").innerHTML = `<div class="empty"><strong>No notes yet.</strong>
      Share a reel with tips, tools or facts you want to keep, and its points are written out here.</div>`;
    return;
  }
  const q = $("#note-search").value.trim().toLowerCase();
  const shown = notes.filter((n) => (!noteTopic || topicOf(n) === noteTopic) &&
    (!q || [n.title, n.topic, ...n.points, ...n.resources.map((r) => `${r.name} ${r.note || ""}`)].join(" ").toLowerCase().includes(q)));
  if (!shown.length) {
    $("#note-list").innerHTML = `<div class="empty"><strong>No notes match.</strong>Try another word, or pick All.</div>`;
    return;
  }
  $("#note-list").innerHTML = shown.map((n) => `
    <article class="note">
      ${n.topic ? `<span class="topic-tag">${esc(n.topic)}</span>` : ""}
      <h2>${esc(n.title)}</h2>
      ${n.points.length ? `<ul class="points">${n.points.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      ${n.resources.length ? `<h3>Mentioned</h3><ul class="resources">${n.resources.map((r) => {
        const url = /^https?:\/\//.test(r.url || "") ? r.url : null;
        const title = r.note ? ` title="${esc(r.note)}"` : "";
        return `<li${title}>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(r.name)}</a>` : esc(r.name)}</li>`;
      }).join("")}</ul>` : ""}
      <p>${sourceLink(n)}</p>
    </article>`).join("");
}
$("#note-search").addEventListener("input", () => drawNotes());

/* ---------- inbox ---------- */

// The steps a reel went through, cheapest first, ending in what it became (see PLAN.md: the cascade).
function path(r, result) {
  const steps = [];
  if (r.job_status === "done" || r.tier) {
    steps.push("Downloaded", "Listened");
    if (r.tier >= 2 || r.status === "unsorted") steps.push("Read on-screen text");
    if (r.tier >= 3 || r.status === "unsorted") steps.push("Looked at frames");
  }
  const sep = `<li class="sep" aria-hidden="true">›</li>`;
  const chips = steps.map((s) => `<li>${s}</li>${sep}`).join("");
  return `<ol class="path" aria-label="Steps taken">${chips}<li class="result">${result}</li></ol>`;
}

async function loadInbox() {
  const reels = await api("/api/reels");
  if (!reels.length) {
    $("#reel-list").innerHTML = `<li class="empty"><strong>No reels yet.</strong>Share a reel to the slopsort bot on Telegram to get started.</li>`;
    return;
  }
  const rank = (r) => (r.job_status === "failed" ? 0 : r.status === "unsorted" ? 1 : 2);
  reels.sort((a, b) => rank(a) - rank(b));
  $("#reel-list").innerHTML = reels.map((r) => {
    let tag;
    if (r.job_status === "failed") tag = `<span class="tag failed">Could not process</span>`;
    else if (r.job_status !== "done") tag = `<span class="tag waiting">Being sorted</span>`;
    else if (r.status === "unsorted") tag = `<span class="tag unsorted">Not sorted</span>`;
    else tag = `<span class="tag type-${esc(r.type)}">${esc(TYPES[r.type] || r.type)}</span>`;
    const options = Object.entries(TYPES).map(([k, v]) => `<option value="${k}" ${k === r.type && r.status === "sorted" ? "selected" : ""}>${v}</option>`).join("");
    return `<li class="reel">
      <img src="/thumb/${esc(r.shortcode)}.jpg" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
      <div>
        <p class="summary">${esc(r.summary || (r.job_status === "failed" ? r.error : "") || r.shortcode)}</p>
        ${path(r, tag)}
        <div class="row">
          ${r.job_status === "done" ? `<label class="source" for="t-${r.reel_id}">File as</label>
            <select id="t-${r.reel_id}" data-id="${r.reel_id}">${r.status === "unsorted" ? `<option value="" selected disabled>Choose a type</option>` : ""}${options}</select>` : ""}
          ${r.job_status === "failed" ? `<button type="button" class="button retry" data-id="${r.reel_id}">Try again</button>` : ""}
          ${sourceLink(r)}
        </div>
      </div>
    </li>`;
  }).join("");
  document.querySelectorAll("#reel-list select").forEach((s) => s.addEventListener("change", async () => {
    try {
      s.disabled = true;
      toast(`Filing as ${TYPES[s.value]}…`);
      await api(`/api/reels/${s.dataset.id}/type`, { method: "POST", body: JSON.stringify({ type: s.value }) });
      s.disabled = false;
      toast(`Filed as ${TYPES[s.value]}`);
      Object.keys(loaded).forEach((k) => { if (k !== "inbox") loaded[k] = false; });
      loadSummary();
    } catch (e) { toast(`Could not change type: ${e.message}`); }
  }));
  document.querySelectorAll("#reel-list .retry").forEach((b) => b.addEventListener("click", async () => {
    await api(`/api/reels/${b.dataset.id}/retry`, { method: "POST" });
    toast("Queued again");
    loaded.inbox = false; show("inbox"); loadSummary();
  }));
}

/* ---------- ask ---------- */

const chatTurns = [];  // sent back with each question so follow-ups work
const KINDS = { recipe: ["Recipe", "type-recipe"], place: ["Place", "type-places"], watch: ["Watch", "type-watch"],
                note: ["Note", "type-info"], event: ["Event", "type-event"] };

// "- " lines become a list, everything else a paragraph
function answerHtml(text) {
  const out = []; let list = [];
  const flush = () => { if (list.length) out.push(`<ul>${list.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>`); list = []; };
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    if (/^[-•*]\s+/.test(line)) list.push(line.replace(/^[-•*]\s+/, ""));
    else { flush(); out.push(`<p>${esc(line)}</p>`); }
  }
  flush();
  return out.join("");
}

function addMessage(cls, html) {
  const li = document.createElement("li");
  li.className = `msg ${cls}`;
  li.innerHTML = html;
  $("#chat").append(li);
  return li;
}

async function askQuestion(question) {
  question = question.trim();
  if (!question) return;
  $("#suggestions").hidden = true;
  $("#clear-chat").hidden = false;
  addMessage("you", `<p>${esc(question)}</p>`);
  const pending = addMessage("bot pending", "<p>Looking through your saves…</p>");
  $("#question").value = "";
  $("#ask-button").disabled = true;
  try {
    const r = await api("/api/ask", { method: "POST", body: JSON.stringify({ question, history: chatTurns }) });
    pending.className = "msg bot";
    pending.innerHTML = answerHtml(r.answer) + (r.items.length ? `<ul class="found">${r.items.map((i) => {
      const [label, cls] = KINDS[i.kind] || [i.kind, ""];
      return `<li><span class="tag ${cls}">${label}</span>
        <a href="${esc(i.tab)}">${esc(i.title)}</a>${i.subtitle ? `<small>${esc(i.subtitle)}</small>` : ""}
        <a class="source" href="${esc(i.url)}" target="_blank" rel="noopener">Reel</a></li>`;
    }).join("")}</ul>` : "");
    chatTurns.push({ role: "user", content: question }, { role: "assistant", content: r.answer });
  } catch (e) {
    pending.className = "msg bot failed";
    pending.innerHTML = `<p>Couldn't answer that: ${esc(e.message)}</p>`;
  } finally {
    $("#ask-button").disabled = false;
    $("#question").focus();
    $("#ask-form").scrollIntoView({ block: "end", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  }
}
$("#ask-form").addEventListener("submit", (e) => { e.preventDefault(); askQuestion($("#question").value); });
document.querySelectorAll(".suggestion").forEach((b) => b.addEventListener("click", () => askQuestion(b.textContent)));
$("#clear-chat").addEventListener("click", () => {
  chatTurns.length = 0;
  $("#chat").innerHTML = "";
  $("#suggestions").hidden = false;
  $("#clear-chat").hidden = true;
  $("#question").focus();
});

/* ---------- start ---------- */

loadSummary().catch(() => {});
setInterval(() => loadSummary().catch(() => {}), 30000);
show(location.hash.slice(1) || "map");

"use strict";
// The knowledge map. It uses the console's helpers (h, api, state, ...) and, like the console,
// puts stored text on the page only as text, never as markup.
// `kept` holds the map of each period for a minute; `data` is the one on screen.
const mapState = { data: null, kept: {}, visit: 0, at: "", days: "", more: 0, places: new Map(), shown: [], frame: 0, openFact: null, turn: 0 };

function forgetMap() { mapState.kept = {}; }  // after anything that changes facts
const KIND_WORDS = { owner: "owner", project: "project", machine: "machine", service: "service", tool: "tool", person: "person", org: "organization", topic: "topic" };
const DAYS = [["", "Everything"], ["7", "7 days"], ["30", "30 days"], ["90", "90 days"]];

function svg(tag, attrs, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attrs || {})) if (value !== undefined && value !== null) node.setAttribute(name, value);
  node.append(...children);
  return node;
}

// What to show

const isTopic = key => key.startsWith("topic:");
const label = key => isTopic(key) ? key.slice(6).replace(/[-:]/g, " ") : nameOf(key);
const kindWord = key => isTopic(key) ? "topic" : KIND_WORDS[kindOf(key)] || kindOf(key);
const plural = (count, one, many = `${one}s`) => `${count.toLocaleString()} ${count === 1 ? one : many}`;

function indexMap(data) {
  data.byKey = new Map(data.nodes.map(node => [node.key, node]));
  data.around = new Map(data.nodes.map(node => [node.key, []]));
  for (const link of data.links) { data.around.get(link.a).push({ key: link.b, link }); data.around.get(link.b).push({ key: link.a, link }); }
  for (const list of data.around.values()) list.sort((one, two) => two.link.strength - one.link.strength);
  data.topicsOf = new Map();
  for (const topic of data.topics) {
    data.byKey.set(`topic:${topic.name}`, { key: `topic:${topic.name}`, kind: "topic", name: topic.name, topic, facts: Object.values(topic.things).reduce((sum, count) => sum + count, 0) });
    if (Object.keys(topic.things).length > 1) for (const [key, count] of Object.entries(topic.things)) data.topicsOf.set(key, [...(data.topicsOf.get(key) || []), { key: `topic:${topic.name}`, count }]);
  }
  for (const list of data.topicsOf.values()) list.sort((one, two) => two.count - one.count);
  return data;
}
const weightOf = node => isTopic(node.key) ? node.facts : node.recent;  // facts learned in the period on screen

// The centre, and what is worth showing around it, most important first.
function choose() {
  const { data, at } = mapState, base = innerWidth <= 860 ? 11 : 20;
  let around;
  if (!at) around = data.nodes.filter(node => node.key !== "owner" && weightOf(node)).sort((one, two) => weightOf(two) - weightOf(one)).map(node => node.key);
  else if (isTopic(at)) around = Object.entries(data.byKey.get(at).topic.things).sort((one, two) => two[1] - one[1]).map(([key]) => key);
  else {
    const near = data.around.get(at).map(item => item.key);
    const topics = (data.topicsOf.get(at) || []).slice(0, 4).map(item => item.key);
    around = [...near.slice(0, base - topics.length), ...topics, ...near.slice(base - topics.length)];
  }
  const centre = at || (data.byKey.has("owner") ? "owner" : null);
  const total = around.length, limit = base + mapState.more;
  return { keys: [...(centre ? [centre] : []), ...around.slice(0, limit)], centre, left: total - Math.min(total, limit) };
}

function chooseLinks(keys, centre) {
  const shown = new Set(keys), { data } = mapState, links = [];
  for (const key of keys) for (const { key: topic } of data.topicsOf.get(key) || [])
    if (shown.has(topic) && (key === centre || topic === centre)) links.push({ a: key, b: topic, strength: 1, topic: true });
  const real = data.links.filter(link => shown.has(link.a) && shown.has(link.b));
  const spokes = real.filter(link => link.a === centre || link.b === centre);
  // Between the others, only each one's strongest link: enough to see groups without a tangle.
  const seen = new Set(), strongest = [];
  for (const link of real.filter(link => link.a !== centre && link.b !== centre).sort((one, two) => two.strength - one.strength)) {
    if (seen.has(link.a) && seen.has(link.b)) continue;
    seen.add(link.a); seen.add(link.b); strongest.push(link);
  }
  return [...strongest, ...spokes, ...links];
}

// Where to put it: the same things always land in the same places.

const CHAR = 6.9, LINE = 15;
function sizeUp(key, centre, biggest) {
  const node = mapState.data.byKey.get(key), text = label(key), shown = text.length > 16 ? `${text.slice(0, 15)}…` : text;
  const r = key === centre ? 26 : isTopic(key) ? 9 : 10 + 12 * Math.sqrt(weightOf(node) / biggest);
  return { key, node, shown, r, w: Math.max(2 * r + 8, shown.length * CHAR + 10), h: 2 * r + LINE + 14 };
}
function layout(keys, links, centre, width) {
  const nodes = mapState.data.byKey, biggest = Math.max(1, ...keys.filter(key => key !== centre && !isTopic(key)).map(key => weightOf(nodes.get(key))));
  const items = keys.map(key => sizeUp(key, centre, biggest));
  const area = items.reduce((sum, item) => sum + item.w * item.h, 0);
  let height = Math.round(Math.max(innerWidth <= 860 ? 380 : 560, area * 2.1 / width));
  const middle = { x: width / 2, y: height / 2 };
  const others = items.filter(item => item.key !== centre);
  const order = [...others].sort((one, two) => one.node.kind.localeCompare(two.node.kind) || one.key.localeCompare(two.key));
  order.forEach((item, index) => {
    const angle = index / order.length * 2 * Math.PI - Math.PI / 2, ring = index % 2 ? .8 : .55;
    item.x = middle.x + Math.cos(angle) * width / 2 * ring; item.y = middle.y + Math.sin(angle) * height / 2 * ring;
  });
  for (const item of items) if (item.key === centre) Object.assign(item, middle);
  const byKey = new Map(items.map(item => [item.key, item]));
  const separate = strength => {
    let clear = true;
    for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
      const one = items[i], two = items[j];
      const across = (one.w + two.w) / 2 + 6 - Math.abs(one.x - two.x), rise = one.y - one.r + one.h / 2 - (two.y - two.r + two.h / 2), down = (one.h + two.h) / 2 + 4 - Math.abs(rise);
      if (across <= 0 || down <= 0) continue;
      clear = false;
      // Something already at the edge cannot go further that way, so then make room up and down instead.
      const [left, right] = one.x < two.x ? [one, two] : [two, one];
      const stuck = left.x - left.w / 2 <= 3 || right.x + right.w / 2 >= width - 3;
      const sideways = across < down && !stuck, push = (sideways ? across : down) * strength;
      const direction = (sideways ? one.x - two.x : rise) >= 0 ? 1 : -1;
      const share = one.key === centre ? 0 : two.key === centre ? 1 : .5;
      one[sideways ? "x" : "y"] += direction * push * share; two[sideways ? "x" : "y"] -= direction * push * (1 - share);
    }
    for (const item of others) {
      item.x = Math.min(width - item.w / 2 - 2, Math.max(item.w / 2 + 2, item.x));
      item.y = Math.min(height - item.h + item.r + 2, Math.max(item.r + 8, item.y));
    }
    return clear;
  };
  for (let step = 0; step < 160; step++) {
    const cool = 1 - step / 160;
    for (const link of links) {
      const one = byKey.get(link.a), two = byKey.get(link.b);
      if (one.key === centre || two.key === centre) continue;
      const dx = two.x - one.x, dy = two.y - one.y, pull = .03 * cool;
      one.x += dx * pull; one.y += dy * pull; two.x -= dx * pull; two.y -= dy * pull;
    }
    separate(.5);
  }
  // Pull apart whatever still overlaps; if things are stuck, spread them out and make room for that.
  for (let step = 1; !separate(.7) && step < 2000; step++) if (step % 30 === 0) {
    const old = middle.y;
    height = Math.round(height * 1.05); middle.y = height / 2;
    for (const item of items) { item.y = middle.y + (item.y - old) * 1.08; if (item.key !== centre) item.x += (item.x - middle.x) * .03; }
  }
  // Fit the height to what is there, so a few things do not float in an empty box.
  const top = Math.min(...items.map(item => item.y - item.r - 6)), bottom = Math.max(...items.map(item => item.y - item.r - 6 + item.h));
  const spare = Math.max(0, (innerWidth <= 860 ? 300 : 460) - (bottom - top)) / 2, margin = 10 + spare;
  for (const item of items) item.y += margin - top;
  height = Math.round(bottom - top + 2 * margin);
  return { items, byKey, height };
}

// Drawing

function shape(kind, r) {
  const polygon = (sides, turn, size = r) => svg("polygon", { class: "shape", points: Array.from({ length: sides }, (_, index) => {
    const angle = turn + index / sides * 2 * Math.PI; return `${(Math.cos(angle) * size).toFixed(1)},${(Math.sin(angle) * size).toFixed(1)}`; }).join(" ") });
  if (kind === "project") return polygon(4, 0, r * 1.12);
  if (kind === "tool") return polygon(6, 0, r * 1.05);
  if (kind === "org") return polygon(5, -Math.PI / 2, r * 1.1);
  if (kind === "service") return polygon(3, -Math.PI / 2, r * 1.2);
  if (kind === "machine") return svg("rect", { class: "shape", x: -r * .9, y: -r * .9, width: r * 1.8, height: r * 1.8, rx: 4 });
  return svg("circle", { class: "shape", r });
}
const colour = kind => `--c: var(--${KINDS[kind] ? kind : "muted"})`;

function draw(focusCentre) {
  const canvas = $("#map-canvas"), width = Math.floor(canvas.clientWidth);
  if (!width) return;
  const { keys, centre, left } = choose(), links = chooseLinks(keys, centre), placed = layout(keys, links, centre, width);
  mapState.shown = placed.items;
  const before = mapState.places, origin = before.get(centre) || { x: width / 2, y: placed.height / 2 };
  canvas.setAttribute("viewBox", `0 0 ${width} ${placed.height}`);
  canvas.style.height = `${placed.height}px`;
  const strongest = Math.max(1, ...links.map(link => link.strength));
  const lines = links.map(link => {
    const about = link.topic ? null : linkWords(link);
    const line = svg("line", { class: `edge${link.topic ? " topic" : ""}${centre && link.a !== centre && link.b !== centre ? " aside" : ""}`, "stroke-width": (1 + 3 * Math.sqrt(link.strength / strongest)).toFixed(1) });
    const hit = svg("line", { class: "edge-hit" });
    if (!link.topic) { hit.append(svg("title", {}, `${label(link.a)} and ${label(link.b)}: ${about}`)); hit.addEventListener("click", () => showWhy(link.a, link.b)); }
    return { link, line, hit };
  });
  const nodes = placed.items.map(item => {
    const kind = item.node.kind, isCentre = item.key === centre;
    const group = svg("g", { class: `node ${kind}${isCentre ? " centre" : ""}`, role: "button", tabindex: isCentre || (!centre && item === placed.items[0]) ? 0 : -1, style: colour(kind),
      "data-key": item.key, "aria-label": `${label(item.key)}, ${kindWord(item.key)}, ${plural(weightOf(item.node), "fact")}`, ...(isCentre ? { "aria-current": "true" } : {}) },
      svg("rect", { class: "touch", x: -item.w / 2, y: -item.r - 6, width: item.w, height: item.h, rx: 8 }), shape(kind, item.r),
      svg("text", { y: item.r + LINE, "text-anchor": "middle" }, item.shown));
    if (item.shown !== label(item.key)) group.append(svg("title", {}, label(item.key)));
    group.addEventListener("click", () => goMap(item.key, false));
    group.addEventListener("keydown", event => nodeKey(event, item));
    return { item, group };
  });
  canvas.replaceChildren(svg("g", {}, ...lines.flatMap(({ line, hit }) => [line, hit])), svg("g", {}, ...nodes.map(({ group }) => group)));
  const put = share => {
    const now = new Map();
    for (const { item, group } of nodes) {
      const from = before.get(item.key) || origin, x = from.x + (item.x - from.x) * share, y = from.y + (item.y - from.y) * share;
      now.set(item.key, { x, y }); group.setAttribute("transform", `translate(${x.toFixed(1)} ${y.toFixed(1)})`);
      if (!before.has(item.key)) group.style.opacity = share;
    }
    for (const { link, line, hit } of lines) {
      const one = now.get(link.a), two = now.get(link.b);
      for (const node of [line, hit]) { node.setAttribute("x1", one.x); node.setAttribute("y1", one.y); node.setAttribute("x2", two.x); node.setAttribute("y2", two.y); }
    }
  };
  cancelAnimationFrame(mapState.frame);
  mapState.places = new Map(placed.items.map(item => [item.key, { x: item.x, y: item.y }]));
  const settled = () => { put(1); delete canvas.dataset.moving; };
  if (!before.size || matchMedia("(prefers-reduced-motion: reduce)").matches) settled();
  else {
    canvas.dataset.moving = "1"; put(0);
    const start = performance.now(), step = now => {
      const share = Math.min(1, Math.max(0, now - start) / 320);
      put(1 - (1 - share) ** 3);
      if (share < 1) mapState.frame = requestAnimationFrame(step); else settled();
    };
    mapState.frame = requestAnimationFrame(step);
  }
  $("#map-more").classList.toggle("hidden", !left);
  $("#map-more").textContent = "Show more";
  $("#map-whole").classList.toggle("hidden", !mapState.at);
  $("#map-legend").replaceChildren(...[...new Set(placed.items.map(item => item.node.kind))].map(kind => {
    const icon = svg("svg", { viewBox: "-9 -9 18 18", width: 16, height: 16, "aria-hidden": "true", style: colour(kind) }, shape(kind, 6));
    return h("span", {}, icon, kind === "owner" ? "You" : kind === "topic" ? "Shared topics" : KINDS[kind] || kind);
  }));
  $("#map-status").textContent = `${centre ? label(centre) : "Map"}: showing ${plural(placed.items.length - (centre ? 1 : 0), "connected thing")}${left ? `, ${left} more not shown` : ""}.`;
  if (focusCentre) canvas.querySelector(".centre")?.focus();
}

function nodeKey(event, item) {
  const ways = { ArrowRight: [1, 0], ArrowLeft: [-1, 0], ArrowDown: [0, 1], ArrowUp: [0, -1] };
  if (event.key === "Enter" || event.key === " ") { event.preventDefault(); goMap(item.key, true); }
  else if (ways[event.key]) {
    event.preventDefault();
    const [x, y] = ways[event.key];
    // The nearest thing that way; wandering off to the side counts double. At the edge, wrap to the far side.
    const far = other => { const along = (other.x - item.x) * x + (other.y - item.y) * y, aside = Math.abs((other.x - item.x) * y) + Math.abs((other.y - item.y) * x);
      return along > 0 ? along + 2 * aside : 1e6 + along + 2 * aside; };
    const next = mapState.shown.filter(other => other !== item).sort((one, two) => far(one) - far(two))[0];
    if (!next) return;
    for (const node of document.querySelectorAll("#map-canvas .node")) node.setAttribute("tabindex", node.dataset.key === next.key ? 0 : -1);
    document.querySelector(`#map-canvas .node[tabindex="0"]`).focus();
  }
}

function goMap(key, keyboard) {
  mapState.keyboard = keyboard;
  const params = new URLSearchParams();
  if (key) params.set("at", key);
  if (mapState.days) params.set("recent", mapState.days);
  go(`#/map${params.size ? `?${params}` : ""}`);
}

// The details beside (or, on a phone, below) the map

const linkWords = link => [link.sources ? plural(link.sources, "shared session") : "", link.named ? `named in ${plural(link.named, "fact")}` : ""].filter(Boolean).join(", ");

function factDetails(fact, options = {}) {
  const body = h("div", { class: "fact-body" }), key = entityKeyOf(fact.topic);
  const details = h("details", { class: "fact" },
    h("summary", {}, h("div", {}, fact.text), h("div", { class: "faint" }, [options.showName && key ? nameOf(key) : "", propertyOf(fact.topic).replace(/[-:]/g, " "),
      `learned ${relative(fact.recorded_at)}`, fact.supersedes ? "updated" : ""].filter(Boolean).join(" · "))), body);
  let loaded = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || loaded) return;
    loaded = true; body.replaceChildren(h("div", { class: "faint" }, "Loading…"));
    try {
      const versions = await api(`/v1/facts/${encodeURIComponent(fact.id)}/versions`);
      body.replaceChildren(h("div", { class: "chain" }, versions.map(version => h("div", { class: `item${version.current ? " current" : ""}` }, h("div", {}, version.text),
        h("div", { class: "faint" }, `${version.current ? "Current" : "Before"} · learned ${day(version.recorded_at)}${version.occurred_at ? ` · happened ${day(version.occurred_at)}` : ""}`),
        h("div", { class: "from" }, h("span", { class: "faint" }, "From"), version.sources.map(source => h("button", { class: "chip", title: `Open this source, ${day(source.recorded_at)}`, onclick: () => openSource(source.id) }, source.agent)))))),
        h("div", { class: "faint" }, versions.length === 1 ? "It has not changed since." : `Changed ${versions.length === 2 ? "once" : `${versions.length - 1} times`}.`),
        h("div", {}, h("button", { class: "btn", onclick: () => openFact(fact) }, "Correct or see more")));
    } catch (error) { loaded = false; body.replaceChildren(h("div", { class: "faint" }, error.message)); }
  });
  return details;
}
function factStack(facts, options = {}) {
  const box = h("div", { class: "facts" });
  let count = 0;
  const more = h("button", { class: "btn", onclick: () => add(25) }, "More facts");
  function add(step) {
    const next = facts.slice(count, count + step); count += next.length;
    more.remove(); box.append(...next.map(fact => factDetails(fact, options)));
    if (count < facts.length) box.append(more);
  }
  add(12);
  if (!facts.length) box.append(h("p", { class: "faint" }, options.empty || "Nothing here."));
  return box;
}
const inWindow = fact => !mapState.days || Date.now() - new Date(fact.recorded_at) <= mapState.days * 864e5;
const inPeriod = () => mapState.days ? ` in the last ${mapState.days} days` : "";
const newest = (list, total) => list.length < total ? ` · newest ${list.length} of ${total}` : "";
const windowWords = () => mapState.days ? `learned in the last ${mapState.days} days` : "newest first";

async function details(focusTitle) {
  const panel = $("#map-panel"), turn = ++mapState.turn, { at, data } = mapState;
  const fill = (...children) => {
    if (turn !== mapState.turn || !panel.isConnected) return;
    panel.replaceChildren(...children.flat().filter(Boolean));
    if (focusTitle === true) { const title = panel.querySelector(".title"); title?.setAttribute("tabindex", "-1"); title?.focus({ preventScroll: true }); }
  };
  const heading = (title, sub) => [h("h2", { class: "title" }, title), h("div", { class: "faint" }, sub)];
  try {
    if (!at) {
      const recent = (await api("/v1/facts?limit=100")).filter(inWindow);
      return fill(heading("Newest", mapState.days ? `Learned in the last ${mapState.days} days` : "What was learned last. Tap anything on the map to see more."), factStack(recent, { showName: true, empty: "Nothing was learned in this time." }));
    }
    if (isTopic(at)) {
      const topic = data.byKey.get(at), facts = (await api(`/v1/map/topic?${new URLSearchParams({ name: topic.name })}`)).filter(inWindow);
      return fill(heading(label(at), `Topic shared by ${plural(Object.keys(topic.topic.things).length, "thing")}`), h("h3", {}, `Facts, ${windowWords()}`), factStack(facts, { showName: true }));
    }
    const node = data.byKey.get(at), entity = await api(`/v1/entities/${encodeURIComponent(at)}`);
    const facts = entity.facts.filter(inWindow), wanted = mapState.openFact;
    const near = data.around.get(at), list = h("div", { class: "near" });
    const row = ({ key, link }) => h("div", { class: "near-row" }, h("button", { class: "near-name", onclick: () => goMap(key, false) }, h("span", { class: "dot", style: { "--c": `var(--${kindOf(key)})` } }), label(key)),
      h("span", { class: "faint" }, linkWords(link)), h("button", { class: "btn ghost", "aria-label": `Why ${label(at)} and ${label(key)} are linked`, onclick: () => showWhy(at, key) }, "Why?"));
    list.append(...near.slice(0, 5).map(row));
    if (near.length > 5) list.append(h("button", { class: "btn", onclick: event => { event.target.remove(); list.append(...near.slice(5).map(row)); } }, `${near.length - 5} more`));
    // A fact picked from search comes first, already open.
    const picked = wanted && entity.facts.find(fact => fact.id === wanted);
    const first = picked ? factDetails(picked) : null;
    if (first) first.open = true;
    mapState.openFact = null;
    fill(heading(label(at), `${kindWord(at)} · ${plural(node.facts, "fact")}`), first ? h("div", { class: "facts" }, first) : null,
      entity.summary ? h("p", { class: "told" }, entity.summary) : h("p", { class: "faint" }, "No summary yet."),
      entity.summary ? h("div", { class: "faint" }, `Summary written by the model${entity.summarized_at ? `, ${relative(entity.summarized_at)}` : ""}. ${entity.dirty ? "Facts have changed since, so it may be out of date." : "Treat it as a hint."}`) : null,
      h("h3", {}, `Facts, ${windowWords()}`), factStack(facts.filter(fact => fact !== picked), { empty: "Nothing was learned in this time." }),
      near.length ? [h("h3", {}, `Connected to${inPeriod()}${node.links > near.length ? ` (strongest ${near.length} of ${node.links})` : ""}`), list] : null,
      h("div", {}, h("a", { class: "btn", href: `#/entity/${encodeURIComponent(at)}` }, "Open full page")));
  } catch (error) { if (signedIn) fill(h("p", { class: "faint" }, error.message)); }
}

async function showWhy(a, b) {
  const panel = $("#map-panel"), turn = ++mapState.turn;
  try {
    const why = await api(`/v1/map/link?${new URLSearchParams({ a, b, ...(mapState.days ? { days: mapState.days } : {}) })}`);
    if (turn !== mapState.turn) return;
    panel.replaceChildren(h("button", { class: "btn ghost", onclick: () => details(true) }, "‹ Back"), h("h2", { class: "title" }, `${label(a)} and ${label(b)}`), h("div", { class: "faint" }, `Why these are linked${mapState.days ? `, from${inPeriod().slice(3)}` : ""}`),
      ...(why.facts.length ? [h("h3", {}, `Facts of one that name the other${newest(why.facts, why.fact_count)}`), factStack(why.facts, { showName: true })] : []),
      ...(why.sources.length ? [h("h3", {}, `Sessions that taught facts about both${newest(why.sources, why.source_count)}`), h("div", {}, why.sources.map(source => h("button", { class: "source-line", onclick: () => openSource(source.id) },
        source.agent, h("span", { class: "faint" }, day(source.recorded_at)))))] : []));
    panel.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    panel.querySelector("button").focus({ preventScroll: true });
  } catch (error) { toast(error.message); }
}

// Finding things and facts by typing

function finder() {
  const input = h("input", { class: "field", type: "search", role: "combobox", placeholder: "Find a person, project, topic or fact", "aria-label": "Find on the map", "aria-expanded": "false", "aria-controls": "map-options", "aria-autocomplete": "list", autocomplete: "off" });
  const box = h("div", { id: "map-options", role: "listbox", class: "map-options hidden", "aria-label": "Matches" });
  let options = [], selected = -1, turn = 0, timer;
  const close = () => { turn++; clearTimeout(timer); options = []; selected = -1; box.classList.add("hidden"); input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); };
  const run = option => { input.value = ""; close(); input.blur(); option.run(); };
  function render() {
    box.replaceChildren(...options.map((option, index) => h("div", { role: "option", id: `map-option-${index}`, "aria-selected": String(index === selected), class: `opt${index === selected ? " sel" : ""}`,
      onmousedown: event => event.preventDefault(), onclick: () => run(option) }, h("span", {}, option.text), " ", h("span", { class: "hint" }, option.hint))));
    if (!options.length) box.append(h("div", { class: "faint", style: { padding: "10px 12px" } }, "Nothing found."));
    box.classList.remove("hidden"); input.setAttribute("aria-expanded", "true");
    if (selected >= 0) { input.setAttribute("aria-activedescendant", `map-option-${selected}`); box.children[selected].scrollIntoView({ block: "nearest" }); }
  }
  input.addEventListener("input", () => {
    const text = input.value.trim(), needle = text.toLowerCase().replace(/\s+/g, "-"), mine = ++turn;
    clearTimeout(timer);
    if (!text) return close();
    const things = [...mapState.data.byKey.values()].filter(node => [node.name, ...(node.aliases || [])].some(name => name.includes(needle)) || (node.key === "owner" && needle === "you"))
      .sort((one, two) => (two.name.startsWith(needle) - one.name.startsWith(needle)) || two.facts - one.facts).slice(0, 6)
      .map(node => ({ text: label(node.key), hint: kindWord(node.key), run: () => goMap(node.key, true) }));
    options = things; selected = -1; if (things.length) render();
    timer = setTimeout(async () => {
      let facts = [];
      try { facts = await api(`/v1/facts?${new URLSearchParams({ q: text, limit: 6 })}`); } catch { /* the things found by name still stand */ }
      if (mine !== turn) return;
      options = [...things, ...facts.map(fact => {
        const key = entityKeyOf(fact.topic), known = mapState.data.byKey.has(key);
        return { text: fact.text, hint: known ? nameOf(key) : "fact", run: () => { if (!known) return openFact(fact); mapState.openFact = fact.id; if (mapState.at === key) details(); else { const params = new URLSearchParams({ at: key }); go(`#/map?${params}`); } } };
      })];
      render();
    }, 250);
  });
  input.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.stopPropagation(); close(); }
    else if (options.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) { event.preventDefault(); selected = (selected + (event.key === "ArrowDown" ? 1 : selected < 0 ? 0 : -1) + options.length) % options.length; render(); }
    else if (event.key === "Enter" && options.length) { event.preventDefault(); run(options[Math.max(selected, 0)]); }
  });
  input.addEventListener("blur", close);
  return h("div", { class: "finder" }, input, box);
}

// The page

async function mapView(params) {
  const asked = params.get("at") || "", wanted = params.get("recent") || "", days = DAYS.some(([value]) => value === wanted) ? wanted : "", visit = ++mapState.visit;
  let kept = mapState.kept[days];
  if (!kept || Date.now() - kept.at > 60000) {
    if (!$("#map-canvas")) loading();
    kept = { data: indexMap(await api(`/v1/map${days ? `?days=${days}` : ""}`)), at: Date.now() };
    // Someone who has gone elsewhere, signed out or asked for something newer meanwhile is not brought back.
    if (visit !== mapState.visit || !signedIn || location.hash.split("?")[0] !== "#/map") return;
    mapState.kept[days] = kept;
  }
  const data = mapState.data = kept.data;
  const at = data.byKey.has(asked) ? asked : "";
  if (at !== mapState.at || days !== mapState.days) mapState.more = 0;
  mapState.at = at; mapState.days = days;
  if (!data.nodes.length) return page(head("Map"), h("div", { class: "card empty" }, "Nothing to draw yet. People, projects and tools appear here as your agents learn about them."));
  if (!$("#map-canvas")) {
    mapState.places = new Map();
    const canvas = svg("svg", { id: "map-canvas", role: "group", "aria-label": "Map of your memory. Arrow keys move between things, Enter opens one, Escape goes back to the whole map." });
    canvas.addEventListener("keydown", event => { if (event.key === "Escape" && mapState.at) { event.stopPropagation(); goMap("", true); } });
    const built = page(h("h1", { class: "sr" }, "Map"),
      h("div", { class: "map-bar" }, finder(), h("div", { class: "seg", role: "group", "aria-label": "Learned when" }, DAYS.map(([value, words]) =>
        h("button", { "data-days": value, onclick: () => { const next = new URLSearchParams(); if (mapState.at) next.set("at", mapState.at); if (value) next.set("recent", value); go(`#/map${next.size ? `?${next}` : ""}`); } }, words)))),
      h("div", { class: "map-split" },
        h("div", { class: "map-stage card" }, h("button", { id: "map-whole", class: "btn hidden", onclick: () => goMap("", true) }, "‹ Whole map"), canvas,
          h("div", { class: "map-foot" }, h("div", { id: "map-legend" }), h("button", { id: "map-more", class: "btn hidden", onclick: () => { mapState.more += 10; draw(); } }))),
        h("section", { id: "map-panel", role: "region", "aria-label": "Details" })),
      h("div", { id: "map-status", class: "sr", role: "status" }));
    built.classList.add("map-page");
    let width = canvas.clientWidth;
    new ResizeObserver(() => { if (canvas.isConnected && canvas.clientWidth && canvas.clientWidth !== width) { width = canvas.clientWidth; mapState.places = new Map(); draw(); } }).observe(canvas);
  }
  for (const button of document.querySelectorAll(".map-bar .seg button")) { const on = button.dataset.days === mapState.days; button.classList.toggle("on", on); button.setAttribute("aria-pressed", String(on)); }
  draw(mapState.keyboard); mapState.keyboard = false;
  $("#main").scrollTop = 0;
  await details();
}

// OrangeDrive admin console. Signs in like the apps, then reads and changes the service through
// /memories/v1/admin/*. Everything from the server is written with textContent, never as HTML.
"use strict";

const API = "/memories/v1";
const TOKEN_KEY = "orangedrive-admin-token";   // this browser tab only (sessionStorage)
const REFRESH_MS = 5000;
const PAGE = 50;
const SVG = "http://www.w3.org/2000/svg";

const $ = (id) => document.getElementById(id);
let me = null;            // {id, email, content, users}
let lastStatus = null;    // the last /admin/status answer
let current = null;       // the open view: {name, arg, refresh, auto}
let timer = null;
let busy = false;

// -- small helpers ----------------------------------------------------------------------

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function svg(tag, attrs) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  return node;
}

const nf = new Intl.NumberFormat();
function num(n) { return n === null || n === undefined ? "–" : nf.format(n); }

function dur(s) {
  if (s === null || s === undefined) return "–";
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min${s % 60 && m < 10 ? ` ${s % 60} s` : ""}`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h} h${m % 60 ? ` ${m % 60} min` : ""}`;
  return `${Math.floor(h / 24)} days${h % 24 ? ` ${h % 24} h` : ""}`;
}
function ago(s) { return s === null || s === undefined ? "never" : (s < 5 ? "just now" : `${dur(s)} ago`); }
function nowS() { return Date.now() / 1000; }
function sinceTs(ts) { return ts ? ago(nowS() - ts) : "never"; }

function bytes(b) {
  if (b === null || b === undefined) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(b < 10 && i ? 1 : 0)} ${u[i]}`;
}

function clock(ts) { return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); }
function when(ts) {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString()
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}
function isoDay(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function dayName(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  const date = new Date(y, m - 1, d);
  const diff = Math.round((date - new Date(new Date().toDateString())) / 86400000);
  const label = date.toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" });
  return diff === 0 ? `Today, ${label}` : diff === 1 ? `Tomorrow, ${label}` : label;
}

// Status: colour + icon + word (never colour alone).
const ICONS = { good: "✓", warning: "!", critical: "✕", info: "i", brand: "•", neutral: "–" };
function pill(level, word) {
  return el("span", { class: `pill ${level}` }, el("span", { class: "icon", "aria-hidden": "true", text: ICONS[level] || "" }), word);
}
const STATE_LEVEL = { pending: "warning", running: "info", done: "good", error: "critical", skipped: "neutral" };
const STATE_WORD = { pending: "waiting", running: "running", done: "done", error: "failed", skipped: "skipped" };
function statePill(s) { return pill(STATE_LEVEL[s] || "neutral", STATE_WORD[s] || s); }

function kv(rows) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of rows) {
    if (v === undefined) continue;
    dl.append(el("dt", { text: k }), el("dd", {}, v instanceof Node ? v : String(v ?? "–")));
  }
  return dl;
}

function cell(v) { return v instanceof Node ? v : document.createTextNode(String(v ?? "–")); }

// columns: [{label, num?, wrap?, err?}] ; rows: arrays of cell values (string/number/Node)
function table(columns, rows, empty) {
  const thead = el("thead", {}, el("tr", {}, columns.map((c) => el("th", { class: c.num ? "num" : null, scope: "col", text: c.label }))));
  const tbody = el("tbody");
  if (!rows.length) tbody.append(el("tr", { class: "empty" }, el("td", { colspan: String(columns.length), text: empty || "Nothing here." })));
  for (const r of rows) {
    tbody.append(el("tr", {}, r.map((v, i) => el("td", { class: columns[i].num ? "num" : columns[i].err ? "err" : columns[i].wrap ? "wrap" : null }, cell(v)))));
  }
  return el("div", { class: "table-wrap" }, el("table", {}, thead, tbody));
}

function meter(label, value, max, text, warnAt, critAt) {
  const pct = max ? Math.max(0, Math.min(100, (100 * value) / max)) : 0;
  const level = critAt !== undefined && pct >= critAt ? "critical" : (warnAt !== undefined && pct >= warnAt ? "warning" : "");
  const word = level === "critical" ? " (high)" : level === "warning" ? " (getting high)" : "";
  const fill = el("div", { class: "fill" });
  fill.style.width = `${pct.toFixed(1)}%`;   // via the DOM: the page's CSP allows no inline style attributes
  return el("div", { class: `meter ${level}` },
    el("div", { class: "row" }, el("span", { text: label }), el("span", { class: "muted", text: text + word })),
    el("div", { class: "track", role: "meter", "aria-label": label, "aria-valuemin": "0", "aria-valuemax": "100",
      "aria-valuenow": String(Math.round(pct)) }, fill));
}

function tile(label, value, note, status, level) {
  return el("div", { class: `tile ${level || ""}` },
    el("div", { class: "label", text: label }), el("div", { class: "value" }, value), status || null,
    note ? el("div", { class: "note", text: note }) : null);
}

function panel(title, body, ...headExtras) {
  return el("section", { class: "panel" },
    el("div", { class: "head" }, el("h2", { text: title }), headExtras.length ? el("div", { class: "toggle" }, headExtras) : null),
    body);
}
function body(...children) { return el("div", { class: "body" }, children); }
function flush(...children) { return el("div", { class: "body flush" }, children); }

function button(text, kind, onclick, extra) {
  return el("button", { type: "button", class: `btn ${kind || ""}`, onclick, ...(extra || {}) }, text);
}

function select(name, options, value) {
  // options: [[value, label]]
  return el("select", { name }, options.map(([v, l]) => {
    const o = el("option", { value: String(v), text: l });
    if (String(v) === String(value ?? "")) o.selected = true;
    return o;
  }));
}

function userOptions(anyLabel) {
  return [["", anyLabel || "All users"], ...(me ? me.users : []).map((u) => [u.id, `${u.id}: ${u.email || "(no email)"}`])];
}
function userName(id) {
  const u = me && me.users.find((x) => x.id === id);
  return u ? (u.email || `user ${id}`) : `user ${id}`;
}

let toastTimer = null;
function toast(msg, error) {
  const t = $("toast");
  t.textContent = msg;
  t.className = error ? "toast error" : "toast";
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, error ? 7000 : 3500);
}

// -- the server ------------------------------------------------------------------------------------

class SignedOut extends Error {}

function token() { return sessionStorage.getItem(TOKEN_KEY); }

async function api(path, options) {
  const t = token();
  if (!t) throw new SignedOut();
  const init = { headers: { Authorization: `Token ${t}` }, cache: "no-store" };
  if (options && options.body !== undefined) {
    init.method = options.method || "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const r = await fetch(API + path, init);
  if (r.status === 401) {
    sessionStorage.removeItem(TOKEN_KEY);
    showLogin("Your session ended. Sign in again.");
    throw new SignedOut();
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `the service answered ${r.status}`;
    const err = new Error(detail);
    err.status = r.status;
    throw err;
  }
  return data;
}

function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== "" && v !== null && v !== undefined) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

// Thumbnails need the sign-in header, so they are fetched and shown as blob: URLs (kept for reuse).
const thumbs = new Map();
const THUMBS_KEPT = 600;
function thumb(url, alt, cls) {
  if (!url) return el("div", { class: `noimg ${cls || ""}`, role: "img", "aria-label": "no picture" });
  const img = el("img", { alt: alt || "", loading: "lazy", class: cls || null, decoding: "async" });
  const ready = thumbs.get(url);
  if (ready === "") return el("div", { class: `noimg ${cls || ""}`, role: "img", "aria-label": "no picture" });
  if (ready) { img.src = ready; return img; }
  const t = token();
  fetch(url, { headers: { Authorization: `Token ${t}` } }).then((r) => (r.ok ? r.blob() : null)).then((b) => {
    if (!b) { thumbs.set(url, ""); return; }
    const u = URL.createObjectURL(b);
    thumbs.set(url, u);
    if (thumbs.size > THUMBS_KEPT) {
      const [oldest] = thumbs.keys();
      URL.revokeObjectURL(thumbs.get(oldest));
      thumbs.delete(oldest);
    }
    img.src = u;
  }).catch(() => {});
  return img;
}

// -- the bar chart (one series, last 60 minutes) ----------------------------------------------

function showTip(evt, title, rows) {
  const t = $("tooltip");
  t.replaceChildren(el("div", { class: "t-title", text: title }),
    ...rows.map(([k, v]) => el("div", { class: "t-row" }, el("span", { text: k }), el("strong", { text: String(v) }))));
  t.hidden = false;
  const pad = 14, w = t.offsetWidth, h = t.offsetHeight;
  let x = evt.clientX + pad, y = evt.clientY - h - pad;
  if (x + w > window.innerWidth - 4) x = evt.clientX - w - pad;
  if (y < 4) y = evt.clientY + pad;
  t.style.left = `${x}px`;
  t.style.top = `${y}px`;
}
function hideTip() { $("tooltip").hidden = true; }

// points: [{at (unix s, minute start), value, rows: [[label, value]]}]
function barChart(title, unit, points, now) {
  const slots = 60;
  const end = Math.floor(now / 60) * 60;
  const byMinute = new Map(points.map((p) => [Math.floor(p.at / 60) * 60, p]));
  const data = [];
  for (let i = slots - 1; i >= 0; i--) {
    const at = end - i * 60;
    data.push(byMinute.get(at) || { at, value: 0, rows: [], empty: true });
  }
  const max = Math.max(1, ...data.map((d) => d.value));
  const W = 720, H = 150, left = 34, right = 6, top = 8, bottom = 20;
  const plotW = W - left - right, plotH = H - top - bottom;
  const band = plotW / slots;
  const barW = Math.min(24, Math.max(2, band - 2));       // 2px surface gap between bars
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img",
    "aria-label": `${title}: last 60 minutes, highest ${num(max)} ${unit} in a minute` });
  for (const v of [0, max / 2, max]) {                       // hairline gridlines, recessive
    const y = top + plotH - (v / max) * plotH;
    root.append(svg("line", { class: v === 0 ? "baseline" : "grid-line", x1: left, x2: W - right, y1: y, y2: y }));
    const label = svg("text", { x: left - 6, y: y + 4, "text-anchor": "end" });
    label.textContent = num(Math.round(v));
    root.append(label);
  }
  for (const [i, txt] of [[0, "60 min ago"], [30, "30 min"], [slots - 1, "now"]]) {
    const t = svg("text", { x: left + band * i + band / 2, y: H - 4, "text-anchor": i === 0 ? "start" : i === slots - 1 ? "end" : "middle" });
    t.textContent = txt;
    root.append(t);
  }
  data.forEach((d, i) => {
    const x = left + band * i + (band - barW) / 2;
    if (d.value > 0) {
      const h = Math.max(1.5, (d.value / max) * plotH);
      const y = top + plotH - h;
      const r = Math.min(4, barW / 2, h);                  // rounded data end, square at the baseline
      const path = svg("path", { class: "bar", d:
        `M${x},${top + plotH} V${y + r} Q${x},${y} ${x + r},${y} H${x + barW - r} Q${x + barW},${y} ${x + barW},${y + r} V${top + plotH} Z` });
      root.append(path);
      d.mark = path;
    }
    const hit = svg("rect", { class: "hit", x: left + band * i, y: top, width: band, height: plotH });
    hit.addEventListener("pointermove", (evt) => {
      if (d.mark) d.mark.classList.add("hover");
      showTip(evt, clock(d.at), d.empty ? [["Nothing recorded", ""]] : [[unit, num(d.value)], ...d.rows]);
    });
    hit.addEventListener("pointerleave", () => { if (d.mark) d.mark.classList.remove("hover"); hideTip(); });
    root.append(hit);
  });
  const tableRows = data.filter((d) => !d.empty).reverse()
    .map((d) => [clock(d.at), num(d.value), d.rows.map(([k, v]) => `${k}: ${v}`).join(", ")]);
  return el("div", {},
    el("div", { class: "chart-title" }, el("strong", { text: title }), el("span", { class: "muted small", text: "last 60 minutes, per minute" })),
    el("div", { class: "chart" }, root),
    el("details", {}, el("summary", { text: "Show as a table" }),
      table([{ label: "Minute" }, { label: unit, num: true }, { label: "Details", wrap: true }], tableRows, "No minutes recorded yet.")));
}

// -- words ------------------------------------------------------------------------------------------

const STAGES = { embed: "Tags and search (CLIP)", faces: "Faces", aesthetic: "Photo quality", ocr: "Text in photos" };
const STORY_TYPES = { on_this_day: "on this day", trip: "trip", person: "person", shuffle: "shuffle", shuffle_all: "shuffle", place: "place", month: "month", year: "year" };
const KINDS = { caption: "Photo caption", story: "Story title", person: "Album title" };
const WORKER_PRIORITY = { "-1": "first", 0: "new photo", 1: "old photo (when idle)" };
const TASKS = {
  crawl: "Look for new files in Seafile now",
  stories: "Build the stories again (today and the next days)",
  recluster: "Group faces into people again",
  backup: "Back up the database now",
  music: "Fetch the story music now",
};

function workerLevel(w) {
  const s = w.last_seen_seconds;
  if (s === null || s === undefined) return ["critical", "never seen"];
  if (s > 300) return ["critical", `stopped (${ago(s)})`];
  if (s > 120) return ["warning", `slow (${ago(s)})`];
  return ["good", "running"];
}
function curatorLevel(c) {
  if (!c.enabled) return ["neutral", "off"];
  if (c.paused) return ["warning", c.paused.until ? `paused until ${when(c.paused.until)}` : "paused"];
  if (!c.state) return ["warning", "not running"];
  if (c.state_age_seconds > 1800) return ["warning", `no news for ${dur(c.state_age_seconds)}`];
  const st = c.state.state || "";
  if (st.startsWith("working")) return ["good", st];
  if (st.includes("waiting for the model")) return ["critical", st];
  return ["info", st];
}
function llmLevel(l, curatorOn) {
  if (!l.configured) return ["neutral", "not configured"];
  if (!l.reachable) return [curatorOn ? "critical" : "neutral", curatorOn ? "unreachable" : "not running"];
  const loaded = (l.loaded || []).length;
  return ["good", loaded ? `${loaded} model${loaded > 1 ? "s" : ""} in memory` : "ready, nothing loaded"];
}
const sumPending = (queue) => Object.values(queue || {}).reduce((n, q) => n + (q.pending || 0), 0);

function photoCell(item, mediaId) {
  const id = mediaId ?? item.media_id;
  const label = item.name || (id ? `photo ${id}` : item.job || "–");
  const inner = el("span", { class: "thumbcell" }, thumb(item.thumb, ""), el("span", { class: "t", text: label }));
  return id && (item.name || item.thumb) ? el("a", { href: `#/photo/${id}` }, inner) : inner;
}

// -- selection tables (checkboxes + mass actions + pages) ---------------------------------------

const selections = {};   // view -> Set of ids, kept across refreshes
function selection(view) { return (selections[view] = selections[view] || new Set()); }

// spec: {view, columns, rows: [{id, cells, selectable}], actions: [Node], total, offset, limit, onPage, empty}
function selectTable(spec) {
  const sel = selection(spec.view);
  const visible = new Set(spec.rows.map((r) => String(r.id)));
  for (const id of [...sel]) if (!visible.has(id)) sel.delete(id);   // only what is on screen stays selected
  const count = el("span", { class: "count" });
  const all = el("input", { type: "checkbox", "aria-label": "Select all on this page" });
  const boxes = [];
  const update = () => {
    count.textContent = `${num(sel.size)} selected`;
    const n = boxes.filter((b) => b.checked).length;
    all.checked = n > 0 && n === boxes.length;
    all.indeterminate = n > 0 && n < boxes.length;
    for (const a of spec.actions) if (a.tagName === "BUTTON") a.disabled = sel.size === 0;
  };
  const tbody = el("tbody");
  if (!spec.rows.length) {
    tbody.append(el("tr", { class: "empty" }, el("td", { colspan: String(spec.columns.length + 1), text: spec.empty || "Nothing here." })));
  }
  for (const r of spec.rows) {
    const id = String(r.id);
    const box = el("input", { type: "checkbox", "aria-label": `Select ${id}` });
    box.checked = sel.has(id);
    const tr = el("tr", { class: box.checked ? "selected" : null },
      el("td", { class: "check" }, r.selectable === false ? null : box),
      r.cells.map((v, i) => el("td", { class: spec.columns[i].num ? "num" : spec.columns[i].err ? "err" : spec.columns[i].wrap ? "wrap" : null }, cell(v))));
    box.addEventListener("change", () => {
      if (box.checked) sel.add(id); else sel.delete(id);
      tr.classList.toggle("selected", box.checked);
      update();
    });
    if (r.selectable !== false) boxes.push(box);
    tbody.append(tr);
  }
  all.addEventListener("change", () => {
    for (const b of boxes) { b.checked = all.checked; b.dispatchEvent(new Event("change")); }
  });
  const thead = el("thead", {}, el("tr", {}, el("th", { class: "check" }, all),
    spec.columns.map((c) => el("th", { class: c.num ? "num" : null, scope: "col", text: c.label }))));
  const parts = [el("div", { class: "table-wrap" }, el("table", {}, thead, tbody)),
    el("div", { class: "mass" }, count, spec.actions)];
  if (spec.total !== undefined) parts.push(pager(spec.total, spec.offset, spec.limit, spec.onPage));
  update();
  return parts;
}

function pager(total, offset, limit, onPage) {
  const from = total ? offset + 1 : 0, to = Math.min(total, offset + limit);
  return el("div", { class: "pager" }, `${num(from)}–${num(to)} of ${num(total)}`,
    button("‹ Previous", "plain small", () => onPage(Math.max(0, offset - limit)), { disabled: offset <= 0 }),
    button("Next ›", "plain small", () => onPage(offset + limit), { disabled: offset + limit >= total }));
}

function ids(view) { return [...selection(view)]; }

async function act(what, fn, confirmText) {
  if (confirmText && !window.confirm(confirmText)) return;
  try {
    const r = await fn();
    for (const sel of Object.values(selections)) sel.clear();   // done with them: the next action starts afresh
    toast(typeof what === "function" ? what(r) : what);
    refreshNow();
  } catch (e) {
    if (!(e instanceof SignedOut)) toast(`Not done: ${e.message}`, true);
  }
}
const changed = (verb) => (r) => `${verb}: ${num(r.changed)} changed` + (r.changed === 0 ? " (running items are left alone)" : "");

// Filter bar: fields are named inputs/selects; Apply calls onApply(values), Reset calls onApply({}).
function filterBar(fields, values, onApply) {
  const form = el("form", { class: "filter" }, fields.map(([label, input]) => el("label", { class: "field" }, label, input)),
    el("div", { class: "actions" }, el("button", { type: "submit", class: "btn" }, "Apply"),
      button("Reset", "plain", () => onApply({}))));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const v = {};
    for (const f of form.elements) if (f.name) v[f.name] = f.value.trim();
    onApply(v);
  });
  return form;
}

// Views keep their filters in the hash: #/worker?status=error&stage=faces
function go(view, params) { location.hash = `#/${view}${qs(params || {})}`; }

// -- the views -----------------------------------------------------------------------------------

const VIEWS = {};

// Dashboard -------------------------------------------------------------------------------------
VIEWS.dashboard = {
  title: "Dashboard", auto: true,
  async load() {
    const d = await status();
    const w = d.worker, c = d.curator, a = d.api, s = d.system;
    const [wl, ww] = workerLevel(w);
    const [cl, cw] = curatorLevel(c);
    const [ll, lw] = llmLevel(d.llm, c.enabled);
    const tileLevel = (l) => (l === "critical" ? "critical" : l === "warning" ? "warning" : l === "good" ? "good" : "info");
    const waitingAi = sumPending(w.queue);
    const capPending = sumPending(c.queue);
    const apiErr = a.last_hour.errors;
    const tiles = el("div", { class: "tiles" },
      tile("Worker", num((w.media.new || 0) + waitingAi), "to index or analyse", pill(wl, ww), tileLevel(wl)),
      tile("Curator", num(capPending), `jobs waiting · ${num(c.done_last_24h)} done in 24 h`, pill(cl, cw), tileLevel(cl)),
      tile("Model server", d.llm.version ? `Ollama ${d.llm.version}` : (d.llm.reachable ? "reachable" : "–"), d.llm.url || "", pill(ll, lw), tileLevel(ll)),
      tile("API calls, last hour", num(a.last_hour.calls), `${num(a.last_hour.pictures)} pictures · up ${dur(a.up_seconds)}`,
        apiErr ? pill("critical", `${num(apiErr)} server errors`) : pill("good", "no server errors"), apiErr ? "critical" : "good"),
      tile("Seafile", s.seafile_reachable ? "reachable" : "unreachable", "checked every 30 s",
        s.seafile_reachable ? pill("good", "ok") : pill("critical", "down"), s.seafile_reachable ? "good" : "critical"),
      tile("Story videos", num((w.renders.pending || 0) + (w.renders.running || 0)), `${num(w.renders.done || 0)} made, ${num(w.renders.error || 0)} failed`,
        w.renders.running ? pill("info", "making one") : pill("neutral", "idle"), w.renders.error ? "warning" : "info"),
    );
    return [tiles, el("div", { class: "grid2" },
      panel("Pi", body(...systemParts(s))),
      panel("Worker", body(...workerSummary(w, d.at)), el("a", { href: "#/worker", text: "Open queue" })),
      panel("Curator", body(...curatorSummary(c)), el("a", { href: "#/curator", text: "Open queue" })),
      panel("Latest failures", flush(failures(w, c))))];
  },
};

function systemParts(s) {
  const parts = [];
  if (s.cpu_percent !== null) parts.push(meter("CPU (whole board)", s.cpu_percent, 100, `${Math.round(s.cpu_percent)}%`, 80, 95));
  if (s.memory_total_mb) {
    const used = s.memory_total_mb - (s.memory_available_mb || 0);
    parts.push(meter("Memory in use", used, s.memory_total_mb, `${bytes(used * 1048576)} of ${bytes(s.memory_total_mb * 1048576)}`, 80, 92));
  }
  if (s.temperature_c !== null) parts.push(meter("Temperature", s.temperature_c, 100, `${Math.round(s.temperature_c)} °C`, 70, 80));
  for (const [label, dk] of Object.entries(s.disks)) {
    if (!dk) continue;
    const name = { data: "Disk: database and music", cache: "Disk: thumbnails and videos", backups: "Disk: backups", import: "Disk: OneDrive import staging" }[label] || label;
    parts.push(meter(name, dk.used_percent, 100, `${Math.round(dk.used_percent)}% used, ${dk.free_gb.toFixed(0)} GB free`,
      s.disk_alert_percent - 10, s.disk_alert_percent));
  }
  parts.push(kv([
    ["Load (1, 5, 15 min)", s.load ? s.load.map((x) => x.toFixed(2)).join(", ") + ` on ${s.cores} cores` : "–"],
    ["Up for", dur(s.uptime_seconds)],
  ]));
  return parts;
}

function workerNow(w) {
  const last = w.minutes.length ? w.minutes[w.minutes.length - 1] : null;
  if (!last) return "–";
  const done = last.indexed + Object.values(last.ai || {}).reduce((a, b) => a + b, 0) + last.docs;
  if (done) return `${num(done)} items done in the last minute`;
  if (!last.waiting_index && !last.waiting_ai) return "all caught up";
  if (last.seafile_down) return "paused: Seafile is unreachable";
  if (!last.idle) return "waiting: the Pi is busy (old photos are analysed only when it is idle)";
  return "nothing done in the last minute";
}

function workerQueueTable(w) {
  const link = (text, params) => el("a", { href: `#/worker${qs(params)}`, text });
  const rows = [["Index new files", num(w.media.new || 0), "", num(w.media.indexed || 0), num(w.media.error || 0)]];
  const stages = [...Object.keys(STAGES), ...Object.keys(w.queue).filter((s) => !STAGES[s])];
  for (const stage of stages) {
    const q = w.queue[stage];
    if (!q) continue;
    rows.push([link(STAGES[stage] || stage, { stage }), link(num(q.pending || 0), { stage, status: "pending" }),
      num(q.running || 0), num(q.done || 0), q.error ? link(num(q.error), { stage, status: "error" }) : "0"]);
  }
  if (Object.keys(w.documents).length) {
    const d = w.documents;
    rows.push(["Text in documents", num(d.pending || 0), "", num((d.done || 0) + (d.skipped || 0)), num(d.error || 0)]);
  }
  return table([{ label: "Queue" }, { label: "Waiting", num: true }, { label: "Running", num: true },
    { label: "Done", num: true }, { label: "Failed", num: true }], rows);
}

function workerPoints(w) {
  return w.minutes.map((m) => {
    const ai = m.ai || {};
    const value = m.indexed + Object.values(ai).reduce((a, b) => a + b, 0) + m.docs;
    const rows = [["indexed", num(m.indexed)], ...Object.entries(ai).map(([k, v]) => [STAGES[k] || k, num(v)])];
    if (m.docs) rows.push(["documents", num(m.docs)]);
    if (m.failed) rows.push(["failed", num(m.failed)]);
    rows.push(["waiting", `${num(m.waiting_index)} to index, ${num(m.waiting_ai)} AI`]);
    if (!m.idle) rows.push(["Pi", "busy"]);
    return { at: m.at, value, rows };
  });
}

function workerSummary(w, at) {
  const [lvl, word] = workerLevel(w);
  return [
    kv([
      ["State", pill(lvl, word)],
      ["Now", workerNow(w)],
      ["Last Seafile check", w.last_crawl ? `${sinceTs(w.last_crawl)} (every ${dur(w.crawl_every_seconds)})` : "never"],
      ["Scans asked by the apps", num(w.crawl_requests)],
      ["Nightly tasks", w.nightly_last ? `last on ${w.nightly_last}, from ${w.nightly_hour}:00` : "not yet"],
      ["Story music", `${num(w.music.tracks)} songs${w.music.updated ? `, updated ${new Date(w.music.updated).toLocaleDateString()}` : ""}`],
    ]),
    el("h3", { text: "Queues" }), workerQueueTable(w),
    barChart("Items done per minute", "items", workerPoints(w), at),
  ];
}

function curatorQueueTable(c) {
  const rows = Object.entries(c.queue).map(([kind, q]) => {
    const p = c.pace[kind];
    const left = q.pending ? (p ? dur(p.work_seconds_left) : "no pace yet") : "done";
    return [el("a", { href: `#/curator${qs({ kind })}`, text: KINDS[kind] || kind }), num(q.pending || 0), num(q.running || 0),
      num(q.done || 0), q.error ? el("a", { href: `#/curator${qs({ kind, status: "error" })}`, text: num(q.error) }) : "0",
      p ? dur(p.avg_seconds) : "–", left];
  });
  return table([{ label: "Queue" }, { label: "Waiting", num: true }, { label: "Running", num: true },
    { label: "Done", num: true }, { label: "Failed", num: true }, { label: "Per job", num: true }, { label: "Model time left", num: true }],
  rows, "Nothing queued yet (the curator plans its work when it starts and every hour).");
}

function curatorSummary(c) {
  const [lvl, word] = curatorLevel(c);
  if (!c.enabled) return [pill(lvl, word), el("p", { class: "muted", text: "The curator is off (LLM_URL is empty for it)." })];
  const st = c.state || {};
  const pending = sumPending(c.queue);
  return [
    kv([
      ["State", pill(lvl, word)],
      ["Why", st.reason || "–"],
      ["Mode", st.mode === "night" ? `night (window ${c.window})` : st.mode === "idle" ? "by day, while the Pi is idle" : (st.mode || "–")],
      ["Model", st.model || c.model],
      ["Running now", c.running.length ? c.running.map((r) => `${r.job} for ${dur(r.seconds)}`).join("; ") : "nothing"],
      ["Done in the last 24 h", num(c.done_last_24h)],
      ["At that pace", pending ? (c.done_last_24h ? `about ${dur((pending / c.done_last_24h) * 86400)} for the ${num(pending)} waiting` : "no jobs done in the last 24 h") : "nothing waiting"],
    ]),
    curatorSwitch(c),
    el("h3", { text: "Queues" }), curatorQueueTable(c),
  ];
}

// Pause or resume the curator: it stops before its next job and the model leaves memory.
const PAUSE_FOR = [["", "until I resume it"], ["1", "for 1 hour"], ["3", "for 3 hours"], ["8", "for 8 hours"],
  ["24", "for 24 hours"], ["168", "for a week"]];
function curatorSwitch(c) {
  if (c.paused) {
    return el("div", { class: "mass flat" },
      el("span", { class: "muted small", text: `Paused ${when(c.paused.at)}${c.paused.until ? `, until ${when(c.paused.until)}` : ", until resumed"}.` }),
      button("Resume curator", "", () => act("The curator goes back to work within a few seconds (the model loads again first)",
        () => api("/admin/curator/resume", { body: {} }))));
  }
  const how = select("hours", PAUSE_FOR, "");
  return el("div", { class: "mass flat" },
    button("Pause curator", "warning", () => act(
      (r) => r.paused.until ? `Paused until ${when(r.paused.until)}` : "Paused until you resume it",
      () => api("/admin/curator/pause", { body: { hours: how.value ? Number(how.value) : null } }),
      "Pause the curator? A job already running finishes first, then the model is unloaded from memory.")),
    how);
}

function failures(w, c) {
  const rows = [
    ...w.errors.map((e) => ({ at: e.updated_at, what: `${STAGES[e.stage] || e.stage}, photo ${e.media_id}`, link: `#/photo/${e.media_id}`, tries: e.attempts, error: e.error })),
    ...c.errors.map((e) => ({ at: e.updated_at, what: e.job, link: `#/curator${qs({ status: "error", kind: e.kind })}`, tries: e.attempts, error: e.error })),
  ].sort((a, b) => b.at - a.at).slice(0, 12);
  return table([{ label: "When", num: true }, { label: "Job" }, { label: "Tries", num: true }, { label: "Error", err: true }],
    rows.map((r) => [when(r.at), el("a", { href: r.link, text: r.what }), r.tries, r.error || ""]), "No failed jobs.");
}

// Worker queue ------------------------------------------------------------------------------------
VIEWS.worker = {
  title: "Worker jobs", auto: true,
  async load(p) {
    const f = { status: p.status || "pending", stage: p.stage || "", user_id: p.user_id || "", media_id: p.media_id || "", offset: p.offset || 0 };
    const d = await api(`/admin/jobs/worker${qs({ ...f, limit: PAGE })}`);
    const stages = [...new Set([...Object.keys(STAGES), ...d.stages])];
    const filters = filterBar([
      ["State", select("status", [["pending", "Waiting"], ["running", "Running"], ["error", "Failed"], ["done", "Done"], ["skipped", "Skipped"], ["all", "Any"]], f.status)],
      ["Step", select("stage", [["", "Any step"], ...stages.map((s) => [s, STAGES[s] || s])], f.stage)],
      ["User", select("user_id", userOptions(), f.user_id)],
      ["Photo id", el("input", { name: "media_id", inputmode: "numeric", size: "8", value: f.media_id })],
    ], f, (v) => go("worker", v));
    const v = "worker";
    const actions = [
      button("Move to top", "", () => act(changed("Moved to the top"), () => api("/admin/jobs/worker", { body: { action: "top", ids: ids(v).map(Number) } }))),
      button("Move to bottom", "plain", () => act(changed("Moved to the bottom"), () => api("/admin/jobs/worker", { body: { action: "bottom", ids: ids(v).map(Number) } }))),
      button("Retry", "info", () => act(changed("Queued again"), () => api("/admin/jobs/worker", { body: { action: "retry", ids: ids(v).map(Number) } }))),
      button("Skip", "warning", () => act(changed("Skipped"), () => api("/admin/jobs/worker", { body: { action: "skip", ids: ids(v).map(Number) } }),
        "Skip the selected jobs? They will not run until you retry them.")),
    ];
    const note = el("p", { class: "muted small" }, f.status === "pending"
      ? "In the order the worker takes them. New photos run at once; old photos (backfill) only while the Pi is idle. “Move to top” runs a job next, even while the Pi is busy."
      : "Newest first.");
    return [filters, panel(`${num(d.total)} jobs`, flush(...selectTable({
      view: v, actions, total: d.total, offset: d.offset, limit: PAGE, onPage: (o) => go("worker", { ...f, offset: o }),
      empty: "No jobs match.",
      columns: [{ label: "#", num: true }, { label: "Job", num: true }, { label: "Photo" }, { label: "User" }, { label: "Step" },
        { label: "State" }, { label: "Priority" }, { label: "Tries", num: true }, { label: "Updated", num: true }, { label: "Error", err: true }],
      rows: d.items.map((j) => ({ id: j.id, selectable: j.status !== "running", cells: [
        j.position ?? "", j.id, photoCell(j), userName(j.user_id), STAGES[j.stage] || j.stage, statePill(j.status),
        WORKER_PRIORITY[j.priority] || String(j.priority), j.attempts, when(j.updated_at), j.error || ""] })),
    }), body(note)))];
  },
};

// Curator queue ---------------------------------------------------------------------------------
VIEWS.curator = {
  title: "Curator jobs", auto: true,
  async load(p) {
    const f = { status: p.status || "pending", kind: p.kind || "", user_id: p.user_id || "", offset: p.offset || 0 };
    const d = await api(`/admin/jobs/curator${qs({ ...f, limit: PAGE })}`);
    const v = "curator";
    const b = d.batch_detail || { jobs: [] };
    const batchPanel = panel("Batch in progress", flush(
      body(kv([
        ["Curator", d.paused ? pill(...curatorLevel({ enabled: true, paused: d.paused })) : "working on its schedule"],
        ["Picked", b.at ? `${when(b.at)} (${sinceTs(b.at)})` : "no batch yet"],
        ["Mode", b.mode || "–"],
        ["Model version", d.model_version],
      ])),
      table([{ label: "Job", num: true }, { label: "What" }, { label: "State" }, { label: "Running for", num: true }, { label: "Error", err: true }],
        b.jobs.map((j) => [j.id, j.job, j.status === "gone" ? pill("neutral", "removed") : statePill(j.status),
          j.running_seconds !== null && j.running_seconds !== undefined ? dur(j.running_seconds) : "", j.error || ""]),
        "The curator has not picked a batch yet."),
      body(curatorSwitch(d)),
    ), button("Plan now", "info small", () => act("The curator plans its work at its next step", () => api("/admin/curator/plan", { body: {} }))));

    const prioritySel = select("priority", Object.entries(d.priorities).filter(([k]) => k !== "-1").map(([k, l]) => [k, `${k}: ${l}`]), "0");
    const actions = [
      button("Move to top", "", () => act(changed("Moved to the top"), () => api("/admin/jobs/curator", { body: { action: "top", ids: ids(v).map(Number) } }))),
      button("Move to bottom", "plain", () => act(changed("Moved to the bottom"), () => api("/admin/jobs/curator", { body: { action: "bottom", ids: ids(v).map(Number) } }))),
      el("span", { class: "muted", text: "Priority" }), prioritySel,
      button("Set priority", "plain", () => act(changed("Priority set"), () => api("/admin/jobs/curator", { body: { action: "priority", ids: ids(v).map(Number), priority: Number(prioritySel.value) } }))),
      button("Retry", "info", () => act(changed("Queued again"), () => api("/admin/jobs/curator", { body: { action: "retry", ids: ids(v).map(Number) } }))),
      button("Skip", "warning", () => act(changed("Skipped"), () => api("/admin/jobs/curator", { body: { action: "skip", ids: ids(v).map(Number) } }),
        "Skip the selected jobs? They will not run until you retry them.")),
    ];
    const filters = filterBar([
      ["State", select("status", [["pending", "Waiting"], ["running", "Running"], ["error", "Failed"], ["done", "Done"], ["skipped", "Skipped"], ["all", "Any"]], f.status)],
      ["Kind", select("kind", [["", "Any kind"], ...Object.entries(KINDS)], f.kind)],
      ["User", select("user_id", userOptions(), f.user_id)],
    ], f, (x) => go("curator", x));
    return [batchPanel, filters, panel(`${num(d.total)} jobs`, flush(...selectTable({
      view: v, actions, total: d.total, offset: d.offset, limit: PAGE, onPage: (o) => go("curator", { ...f, offset: o }),
      empty: "No jobs match.",
      columns: [{ label: "#", num: true }, { label: "Job", num: true }, { label: "What" }, { label: "Kind" }, { label: "User" },
        { label: "Priority" }, { label: "State" }, { label: "Tries", num: true }, { label: "Updated", num: true }, { label: "Error", err: true }],
      rows: d.items.map((j) => ({ id: j.id, selectable: j.status !== "running", cells: [
        j.position ?? "", j.id, j.kind === "caption" ? photoCell(j, j.media_id) : j.job, KINDS[j.kind] || j.kind, userName(j.user_id),
        `${j.priority}: ${j.priority_name}`,
        el("span", { class: "chips" }, statePill(j.status), j.in_batch ? pill("brand", "in batch") : null, j.old_model ? pill("neutral", "old model") : null),
        j.attempts, when(j.updated_at), j.error || ""] })),
    }), body(el("p", { class: "muted small", text: "Lower priority numbers run first. Changes apply from the curator's next batch; running jobs are left alone." }))))];
  },
};

// Story videos ----------------------------------------------------------------------------------
VIEWS.videos = {
  title: "Story videos", auto: true,
  async load(p) {
    const f = { status: p.status || "", offset: p.offset || 0 };
    const d = await api(`/admin/renders${qs({ ...f, limit: PAGE })}`);
    const v = "videos";
    const actions = [
      button("Retry", "info", () => act(changed("Queued again"), () => api("/admin/renders", { body: { action: "retry", story_ids: ids(v) } }))),
      button("Cancel", "danger", () => act(changed("Cancelled"), () => api("/admin/renders", { body: { action: "cancel", story_ids: ids(v) } }),
        "Cancel the selected videos? Waiting and failed requests are removed; the apps can ask again.")),
    ];
    return [filterBar([
      ["State", select("status", [["", "Any"], ["pending", "Waiting"], ["running", "Running"], ["error", "Failed"], ["done", "Done"]], f.status)],
    ], f, (x) => go("videos", x)), panel(`${num(d.total)} videos`, flush(...selectTable({
      view: v, actions, total: d.total, offset: d.offset, limit: PAGE, onPage: (o) => go("videos", { ...f, offset: o }),
      empty: "No story videos asked for yet.",
      columns: [{ label: "Story" }, { label: "Type" }, { label: "For", num: true }, { label: "User" }, { label: "State" },
        { label: "Song" }, { label: "Ahead", num: true }, { label: "Asked", num: true }, { label: "Error", err: true }],
      rows: d.items.map((r) => ({ id: r.story_id, selectable: r.status !== "running", cells: [
        r.title || r.story_id, r.type ? (STORY_TYPES[r.type] || r.type.replace(/_/g, " ")) : "–", r.for_date || "–", userName(r.user_id), statePill(r.status),
        r.music === "" ? "none" : (r.music || "–"), r.queued ?? "", when(r.requested_at), r.error || ""] })),
    }), body(el("p", { class: "muted small", text: "One video is made at a time, at low priority. A running video finishes before anything else starts." }))))];
  },
};

// Photos ----------------------------------------------------------------------------------------
function contentBanner() {
  return me && me.content === "own"
    ? el("div", { class: "banner info" }, "You see your own photos only. To see every user's photos here, set ", el("code", { text: "ADMIN_CONTENT_ALL=1" }), " in .env.")
    : null;
}

VIEWS.photos = {
  title: "Photos and results", auto: false,
  async load(p) {
    const f = { has: p.has || "", q: p.q || "", user_id: p.user_id || "", offset: Number(p.offset || 0) };
    const limit = 48;
    const d = await api(`/admin/media${qs({ ...f, limit })}`);
    const fields = [
      ["Search", el("input", { name: "q", placeholder: "File name or photo id", value: f.q, size: "24" })],
      ["Has", select("has", [["", "Anything"], ["caption", "A caption (newest first)"], ["tags", "Tags"], ["faces", "Faces"], ["text", "Text in the photo"], ["failed", "A failed job"]], f.has)],
    ];
    if (me && me.content === "all") fields.push(["User", select("user_id", userOptions(), f.user_id)]);
    const grid = el("div", { class: "photos" }, d.items.map((m) => el("a", { class: "photo", href: `#/photo/${m.id}` },
      thumb(m.thumb, m.name),
      el("div", { class: "meta" },
        el("div", { class: "cap", text: m.caption || m.name }),
        el("div", { class: "chips" }, m.people.map((n) => el("span", { class: "chip person", text: n })), m.tags.map((t) => el("span", { class: "chip", text: t }))),
        el("div", { class: "muted", text: [m.taken ? m.taken.slice(0, 10) : null, m.place].filter(Boolean).join(" · ") || `photo ${m.id}` })))));
    return [contentBanner(), filterBar(fields, f, (x) => go("photos", x)),
      d.items.length ? grid : el("p", { class: "muted", text: "No photos match." }),
      pager(d.total, d.offset, limit, (o) => go("photos", { ...f, offset: o }))];
  },
};

VIEWS.photo = {
  title: "Photo", auto: false,
  async load(p, arg) {
    const m = await api(`/admin/media/${encodeURIComponent(arg)}`);
    setTitle(`Photo ${m.id}`);
    const fig = el("div", { class: "figure" }, thumb(m.thumb, m.path));
    for (const face of m.faces) {
      const [x, y, w, h] = face.box;
      const box = el("div", { class: "facebox" }, el("span", { text: face.person || (face.person_id ? `person ${face.person_id}` : "unknown") }));
      box.style.left = `${x * 100}%`; box.style.top = `${y * 100}%`;
      box.style.width = `${w * 100}%`; box.style.height = `${h * 100}%`;
      fig.append(box);
    }
    const s = m.scores;
    const scoreRow = (label, v, max) => {
      if (v === null || v === undefined) return [label, "–"];
      const bar = el("span", { class: "scorebar" });
      bar.style.width = `${Math.max(2, Math.min(80, (80 * v) / (max || 1)))}px`;
      return [label, el("span", {}, Number(v).toFixed(2), bar)];
    };
    const left = el("div", { class: "stack" }, fig,
      panel("File", body(kv([
        ["Library", m.library || "–"], ["Path", m.path], ["Owner", userName(m.user_id)], ["Kind", m.kind], ["State", statePill(m.status === "indexed" ? "done" : m.status)],
        ["Size", `${bytes(m.size)}${m.width ? `, ${m.width} × ${m.height}` : ""}${m.duration ? `, ${dur(m.duration)}` : ""}`],
        ["Taken", m.taken ? `${m.taken} (from ${m.date_source || "?"})` : "–"], ["Camera", m.camera || "–"],
        ["Place", m.place || (m.lat ? `${m.lat.toFixed(4)}, ${m.lon.toFixed(4)}` : "–")],
      ]))),
      panel("Scores", body(kv([
        scoreRow("Photo quality", s.aesthetic, 10), scoreRow("Sharpness", s.sharpness, 1), scoreRow("Brightness", s.brightness, 1),
        ["Screenshot", s.screenshot ? "yes" : "no"],
        ["Duplicate of", s.duplicate_of ? el("a", { href: `#/photo/${s.duplicate_of}`, text: `photo ${s.duplicate_of}` }) : "–"],
      ]))));

    const cap = m.caption;
    const right = el("div", { class: "stack" },
      panel("Caption (curator)", body(cap ? [
        el("p", { text: cap.caption }),
        el("div", { class: "chips" }, cap.tags.map((t) => el("span", { class: "chip added", title: "added by the curator", text: `+ ${t}` })),
          cap.rejected.map((t) => el("span", { class: "chip removed", title: "tag the curator rejected", text: t }))),
        el("p", { class: "muted small", text: `${cap.model_version}${cap.model_version !== m.model_version ? " (an older model)" : ""} · ${when(cap.updated_at)}` }),
      ] : el("p", { class: "muted", text: "No caption yet." }))),
      panel("Tags (CLIP)", flush(table([{ label: "Tag" }, { label: "Score", num: true }],
        m.tags.map((t) => { const bar = el("span", { class: "scorebar" }); bar.style.width = `${Math.round(80 * t.score)}px`; return [t.label, el("span", {}, t.score.toFixed(2), bar)]; }),
        "No tags yet."))),
      panel("Faces", flush(table([{ label: "Face", num: true }, { label: "Person" }, { label: "How" }, { label: "Detection", num: true }, { label: "Model" }],
        m.faces.map((f) => [f.id, f.person || (f.person_id ? `person ${f.person_id}` : "not grouped"), f.source || "auto",
          f.score !== null ? f.score.toFixed(2) : "–", f.model_version || "–"]), "No faces found."))),
      panel("Text in the photo (OCR)", body(m.text && m.text.text ? [el("pre", { text: m.text.text }), el("p", { class: "muted small", text: m.text.model_version })]
        : el("p", { class: "muted", text: m.text ? "Checked: no text." : "Not read yet." }))),
      panel("Jobs", flush(table([{ label: "Job", num: true }, { label: "Step" }, { label: "State" }, { label: "Tries", num: true }, { label: "Model" }, { label: "Updated", num: true }, { label: "Error", err: true }],
        [...m.jobs.map((j) => [j.id, STAGES[j.stage] || j.stage, statePill(j.status), j.attempts, j.model_version || "–", when(j.updated_at), j.error || ""]),
          ...m.curator_jobs.map((j) => [j.id, "Caption (curator)", statePill(j.status), j.attempts, j.model_version, when(j.updated_at), j.error || ""])],
        "No jobs."))),
      redoPanel(m));
    return [el("p", {}, el("a", { href: "#/photos", text: "‹ Back to photos" })), el("div", { class: "detail" }, left, right)];
  },
};

function redoPanel(m) {
  const boxes = Object.entries(STAGES).map(([k, l]) => [k, el("input", { type: "checkbox", value: k }), l]);
  const capBox = el("input", { type: "checkbox" });
  const warn = el("div", { class: "banner", hidden: true }, "Running faces again forgets the people fixes made on this photo (names, moves, removed faces).");
  boxes.find(([k]) => k === "faces")[1].addEventListener("change", (e) => { warn.hidden = !e.target.checked; });
  return panel("Run again", body(
    el("p", { class: "muted small", text: "The chosen steps run again on this photo, first in line." }),
    el("div", { class: "chips" }, boxes.map(([, b, l]) => el("label", { class: "toggle" }, b, l)), el("label", { class: "toggle" }, capBox, "New caption (curator)")),
    warn,
    el("p", {}, button("Run again", "warning", () => {
      const stages = boxes.filter(([, b]) => b.checked).map(([k]) => k);
      if (!stages.length && !capBox.checked) { toast("Choose at least one step.", true); return; }
      act((r) => `Queued: ${num(r.jobs)} steps${r.caption ? " and a caption" : ""}`,
        () => api(`/admin/media/${m.id}/redo`, { body: { stages, caption: capBox.checked } }),
        stages.includes("faces") ? "Run faces again? The people fixes on this photo will be lost." : null);
    }))));
}

// Stories -------------------------------------------------------------------------------------------
VIEWS.stories = {
  title: "Upcoming stories", auto: false,
  async load(p) {
    const f = { start: p.start || isoDay(new Date()), days: p.days || "3", user_id: p.user_id || "" };
    const d = await api(`/admin/stories${qs(f)}`);
    const fields = [
      ["From", el("input", { type: "date", name: "start", value: f.start })],
      ["Days", select("days", [1, 2, 3, 5, 7, 14].map((n) => [n, `${n} day${n > 1 ? "s" : ""}`]), f.days)],
    ];
    if (me && me.content === "all") fields.push(["User", select("user_id", userOptions(), f.user_id)]);
    const rebuild = panel("Build again", body(
      el("p", { class: "muted small", text: "Stories are built every night for the coming days. Building again replaces the stories that are not hidden; the apps see the change on their next refresh." }),
      el("p", {}, button("Rebuild stories now", "", () => act("Asked the worker to build the stories again (see Tasks)",
        () => api("/admin/tasks", { body: { kind: "stories", user_id: f.user_id ? Number(f.user_id) : null, days: Number(f.days) } }))))));
    const byDate = new Map(d.dates.map((x) => [x, []]));
    for (const s of d.stories) (byDate.get(s.date) || byDate.set(s.date, []).get(s.date)).push(s);
    const days = [...byDate.entries()].map(([date, list]) => el("div", { class: "day" },
      el("h2", { text: `${dayName(date)} (${list.length} ${list.length === 1 ? "story" : "stories"})` }),
      list.length ? list.map(storyPanel) : el("p", { class: "muted", text: "No stories built for this day yet." })));
    return [contentBanner(), filterBar(fields, f, (x) => go("stories", x)), ...days, rebuild];
  },
};

function storyPanel(s) {
  const titleState = s.ai_title ? pill("good", "AI title") : s.title_job ? statePill(s.title_job.status) : pill("neutral", "built title");
  return el("section", { class: `panel ${s.hidden ? "hidden-story" : ""}` }, body(el("div", { class: "story" },
    el("div", {},
      el("div", { class: "title", text: s.title }),
      el("div", { class: "sub", text: s.subtitle || "" }),
      el("div", { class: "chips" }, pill("info", STORY_TYPES[s.type] || s.type.replace(/_/g, " ")), titleState, s.hidden ? pill("warning", "hidden") : null,
        s.video ? el("span", { class: "chip", text: `video: ${STATE_WORD[s.video] || s.video}` }) : null,
        el("span", { class: "chip", text: `score ${s.score}` }), el("span", { class: "chip", text: userName(s.user_id) }),
        el("span", { class: "chip", text: `${s.items.length} items` })),
      s.ai_title && s.built_title !== s.title ? el("div", { class: "muted small", text: `Built title: ${s.built_title}` }) : null),
    el("div", { class: "acts" },
      button("New title", "info small", () => act("A new title is first in the curator's line", () => api(`/admin/stories/${encodeURIComponent(s.id)}`, { body: { action: "title" } }))),
      s.hidden
        ? button("Show", "plain small", () => act("Shown again", () => api(`/admin/stories/${encodeURIComponent(s.id)}`, { body: { action: "unhide" } })))
        : button("Hide", "warning small", () => act("Hidden from the apps", () => api(`/admin/stories/${encodeURIComponent(s.id)}`, { body: { action: "hide" } }),
          `Hide “${s.title}” from the apps?`))),
    el("div", { class: "strip" }, s.items.map((i) => el("a", { href: `#/photo/${i.media_id}`, title: i.caption || `photo ${i.media_id}` }, thumb(i.thumb, i.caption || "")))))));
}

// Tasks -----------------------------------------------------------------------------------------------
VIEWS.tasks = {
  title: "Tasks", auto: true,
  async load() {
    const d = await api("/admin/tasks");
    const kind = select("kind", d.kinds.map((k) => [k, TASKS[k] || k]), "crawl");
    const user = select("user_id", userOptions("Every user"), "");
    const days = select("days", [1, 2, 3, 5, 7, 14].map((n) => [n, `${n} day${n > 1 ? "s" : ""}`]), "2");
    const daysField = el("label", { class: "field" }, "Days (stories)", days);
    const sync = () => { daysField.hidden = kind.value !== "stories"; };
    kind.addEventListener("change", sync);
    sync();
    const form = el("form", { class: "filter" }, el("label", { class: "field" }, "Task", kind), el("label", { class: "field" }, "For", user), daysField,
      el("div", { class: "actions" }, el("button", { type: "submit", class: "btn" }, "Run")));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      act("Asked the worker; it starts the task within a minute", () => api("/admin/tasks", { body: {
        kind: kind.value, user_id: user.value ? Number(user.value) : null, days: Number(days.value) } }));
    });
    return [panel("Ask the worker", body(form, el("p", { class: "muted small", text: "The worker runs one task at a time, between its other jobs. Asking twice for the same task while it waits counts once." }))),
      panel("Recent tasks", flush(table(
        [{ label: "Id", num: true }, { label: "Task" }, { label: "For" }, { label: "State" }, { label: "Asked", num: true },
          { label: "Took", num: true }, { label: "Result", wrap: true }],
        d.tasks.map((t) => [t.id, TASKS[t.kind] || t.kind, t.user_id ? userName(t.user_id) : "every user", statePill(t.status),
          when(t.requested_at), t.finished_at && t.started_at ? dur(t.finished_at - t.started_at) : t.started_at ? `${dur(nowS() - t.started_at)} so far` : "–",
          t.result || ""]),
        "No tasks asked for yet.")))];
  },
};

// Model server -----------------------------------------------------------------------------------------
VIEWS.llm = {
  title: "Model server", auto: true,
  async load() {
    const d = await status();
    const l = d.llm, c = d.curator;
    const [lvl, word] = llmLevel(l, c.enabled);
    const parts = [panel("Server", body(pill(lvl, word), kv([
      ["Address", l.url || "LLM_URL is not set for the API container"],
      ["Answered in", l.ms !== undefined ? `${l.ms} ms` : "–"],
      ["Version", l.version || (l.reachable && !l.ollama ? "not Ollama (no details)" : "–")],
      ["Curator model", c.model],
      ["Problem", l.error || undefined],
    ])))];
    if (l.ollama) {
      const now = nowS();
      parts.push(el("div", { class: "grid2" },
        panel("In memory", flush(table([{ label: "Model" }, { label: "Size", num: true }, { label: "Context", num: true }, { label: "Unloads", num: true }],
          (l.loaded || []).map((m) => [m.name, bytes(m.size), num(m.context),
            m.expires_at ? (Date.parse(m.expires_at) / 1000 > now + 86400 * 365 ? "never" : `in ${dur(Date.parse(m.expires_at) / 1000 - now)}`) : "–"]),
          "No model in memory (it loads on the next job and unloads after 10 idle minutes)."))),
        panel("Installed", flush(table([{ label: "Model" }, { label: "Size", num: true }, { label: "Changed", num: true }],
          (l.installed || []).map((m) => [m.name, bytes(m.size), m.modified_at ? when(Date.parse(m.modified_at) / 1000) : "–"]),
          "No models installed yet.")))));
    }
    parts.push(panel("Curator", body(...curatorSummary(c))),
      panel("Last curator jobs", flush(table([{ label: "Finished", num: true }, { label: "Job" }, { label: "Took", num: true }, { label: "Mode" }, { label: "Result", wrap: true }],
        c.recent.slice(0, 25).map((j) => [when(j.at), j.job, dur(j.seconds), j.mode || "–",
          j.ok ? pill("good", "done") : el("span", {}, pill("critical", "failed"), " ", j.error || "")]),
        "No jobs finished since this was added."))));
    return parts;
  },
};

// API --------------------------------------------------------------------------------------------------
VIEWS.api = {
  title: "API", auto: true,
  async load() {
    const d = await status();
    const a = d.api, h = a.last_hour;
    const points = a.minutes.map((m) => ({
      at: m.at, value: m.calls,
      rows: [["pictures", num(m.pictures)], ["server errors", num(m.errors)], ["refused (sign-in)", num(m.rejected)],
        ["slow (over 1 s)", num(m.slow)], ["average", `${Math.round((1000 * m.seconds) / Math.max(1, m.calls + m.pictures))} ms`]],
    }));
    return [
      el("div", { class: "tiles" },
        tile("Calls, last hour", num(h.calls), `${num(h.pictures)} pictures`, null, "info"),
        tile("Server errors", num(h.errors), "last hour", h.errors ? pill("critical", "errors") : pill("good", "none"), h.errors ? "critical" : "good"),
        tile("Slow calls", num(h.slow), "over 1 s, last hour", h.slow ? pill("warning", "slow") : pill("good", "none"), h.slow ? "warning" : "good"),
        tile("Refused", num(h.rejected), "sign-in, last hour", null, "info"),
        tile("In progress", num(a.in_flight), `up ${dur(a.up_seconds)}`, null, "info")),
      panel("Calls per minute", body(barChart("Calls per minute (pictures not included)", "calls", points, d.at),
        el("p", { class: "muted small", text: "Counted by this API process since it started; the admin page's own calls are left out. Routes are shown as templates, never with the names or ids asked for." }))),
      el("div", { class: "grid2" },
        panel("Busiest routes since start", flush(table([{ label: "Route" }, { label: "Calls", num: true }, { label: "Average", num: true }, { label: "Slowest", num: true }, { label: "Errors", num: true }],
          a.routes.map((r) => [r.route, num(r.calls), `${num(r.avg_ms)} ms`, `${num(r.max_ms)} ms`, num(r.errors)]), "No calls yet."))),
        panel("Recent problems", flush(table([{ label: "When", num: true }, { label: "Call" }, { label: "Answer", num: true }, { label: "Took", num: true }, { label: "User", num: true }],
          a.problems.map((p) => [when(p.at), `${p.method} ${p.route}`, p.status, `${num(p.ms)} ms`, p.user ?? "–"]), "No errors or slow calls.")))),
    ];
  },
};

// Users ------------------------------------------------------------------------------------------------
VIEWS.users = {
  title: "Users", auto: true,
  async load() {
    const d = await status();
    return [panel(`${d.users.length} users`, flush(table(
      [{ label: "Id", num: true }, { label: "Account" }, { label: "Photos and videos", num: true }, { label: "To index", num: true },
        { label: "Libraries", num: true }, { label: "Last seen", num: true }, { label: "Sign-in" }, { label: "" }],
      d.users.map((u) => [u.id, u.email, num(u.media), num(u.to_index), num(u.libraries), sinceTs(u.last_seen),
        u.needs_login ? pill("warning", "needs to sign in again") : pill("good", "ok"),
        el("span", { class: "chips" }, el("a", { href: `#/worker${qs({ user_id: u.id })}`, text: "jobs" }),
          el("a", { href: `#/curator${qs({ user_id: u.id })}`, text: "curator" }))]),
      "Nobody has signed in yet.")))];
  },
};

// OneDrive import ---------------------------------------------------------------------------------------
const RUN_STATE = { planning: ["info", "listing OneDrive"], running: ["info", "running"], paused: ["warning", "paused"],
  done: ["good", "done"], cancelled: ["neutral", "cancelled"], error: ["critical", "failed"] };
const BATCH_STATE = { planned: ["neutral", "waiting"], downloading: ["info", "downloading"], uploading: ["info", "uploading"],
  indexing: ["info", "indexing"], done: ["good", "done"], error: ["critical", "files failed"] };
// What the admin typed in the forms survives the page's refreshes.
const importForm = { text: "", source: "", repo: "", newLibrary: "", target: "/OneDrive", batch: "100", bw: "0",
  onlyMedia: false, waitIndex: true, browsing: false, browsePath: "" };
let importLibraries = null;
const folderCache = new Map();   // OneDrive path -> its folders, so refreshes do not ask OneDrive again

function bound(input, key, prop) {
  const p = prop || (input.type === "checkbox" ? "checked" : "value");
  input[p] = importForm[key];
  input.addEventListener(input.type === "checkbox" || input.tagName === "SELECT" ? "change" : "input", () => { importForm[key] = input[p]; });
  return input;
}

function runPill(r) {
  const live = r.status === "running" || r.status === "planning";
  if (live && r.want === "pause") return pill("warning", "pausing…");
  if (r.want === "cancel") return pill("critical", "cancelling…");
  if (r.status === "paused" && r.want === "run") return pill("info", "starting…");
  const [lvl, word] = RUN_STATE[r.status] || ["neutral", r.status];
  return pill(lvl, word);
}

const runAct = (id, action, done, confirmText) => act(done, () => api(`/admin/import/runs/${id}`, { body: { action } }), confirmText);

VIEWS.import = {
  title: "OneDrive import", auto: true,
  async load() {
    const d = await api("/admin/import");
    const parts = [connectionPanel(d)];
    if (d.active) parts.push(...activeRun(d.active));
    else if (d.account) parts.push(await newImportPanel(d));
    if (d.staging) {
      const s = d.staging;
      parts.push(panel("Staging disk", body(
        meter(s.path, s.total - s.free, s.total, `${bytes(s.free)} free of ${bytes(s.total)}`, 80, 92),
        el("p", { class: "muted small", text: `A batch is downloaded here, checked, uploaded to Seafile, then deleted. ` +
          (s.same_disk ? "It is on Seafile's disk, so a batch needs twice its size free" : "It is on another disk than Seafile, so a batch needs its own size free") +
          `, plus ${bytes(s.reserve)} to spare (IMPORT_RESERVE_GB, IMPORT_SAME_DISK).` }))));
    } else parts.push(el("div", { class: "banner" }, "The staging folder is missing: set IMPORT_PATH in .env (on the big disk) and recreate the containers."));
    if (d.runs.length) {
      parts.push(panel("Imports", flush(table(
        [{ label: "Id", num: true }, { label: "From OneDrive" }, { label: "To" }, { label: "State" }, { label: "Files", num: true },
          { label: "Done", num: true }, { label: "Started", num: true }, { label: "Finished", num: true }],
        d.runs.map((r) => [r.id, r.source || "all of OneDrive", `${r.repo_name}${r.target !== "/" ? r.target : ""}`, runPill(r),
          num(r.files), r.bytes ? `${bytes(r.done_bytes)} of ${bytes(r.bytes)}` : "–", when(r.created_at), when(r.finished_at)])))));
    }
    const active = d.active;
    $("count-import").textContent = active && ["running", "planning"].includes(active.status) ? "1" : "";
    return parts;
  },
};

function connectionPanel(d) {
  const a = d.account;
  if (a) {
    const parts = [kv([
      ["Account", a.name || "–"], ["Drive", a.drive_type === "personal" ? "OneDrive (personal)" : `OneDrive for ${a.drive_type}`],
      ["Connected", when(a.connected_at)],
    ])];
    if (a.total) parts.push(meter("OneDrive space used (when connected)", a.used, a.total, `${bytes(a.used)} of ${bytes(a.total)}`));
    return panel("OneDrive", body(...parts),
      button("Disconnect", "danger small", () => act("OneDrive disconnected", () => api("/admin/import/onedrive", { method: "DELETE", body: {} }),
        "Disconnect OneDrive? The stored login is deleted; files already copied stay in Seafile.")));
  }
  const text = bound(el("textarea", { rows: "4", class: "paste", placeholder: '{"access_token":"…","token_type":"Bearer","refresh_token":"…","expiry":"…"}',
    spellcheck: "false", autocomplete: "off" }), "text");
  return panel("Connect OneDrive", body(
    el("ol", { class: "steps" },
      el("li", {}, "On a computer with a browser, install rclone (rclone.org/downloads)."),
      el("li", {}, "Run ", el("code", { text: 'rclone authorize "onedrive"' }), ", sign in to Microsoft and allow access."),
      el("li", {}, "Copy what it prints between the arrows (starting with ", el("code", { text: '{"access_token"' }), ") and paste it here.")),
    text,
    el("p", { class: "muted small", text: "The login is checked with Microsoft and kept encrypted on the Pi (MEMORIES_SECRET_KEY). It can read your OneDrive; nothing is ever deleted there." }),
    el("p", {}, button("Connect", "", () => act((r) => `Connected${r.name ? ` to ${r.name}'s OneDrive` : ""}`, async () => {
      const r = await api("/admin/import/onedrive", { body: { text: importForm.text } });
      importForm.text = "";
      return r;
    })))));
}

async function newImportPanel(d) {
  if (!importLibraries) {
    try { importLibraries = (await api("/admin/import/libraries")).libraries.filter((l) => !l.encrypted); }
    catch (e) { if (e instanceof SignedOut) throw e; importLibraries = []; }
  }
  if (!importForm.repo && importLibraries.length) importForm.repo = importLibraries[0].id;
  const libSel = bound(select("repo", [...importLibraries.map((l) => [l.id, l.name]), ["new", "New library…"]], importForm.repo), "repo");
  const newLib = bound(el("input", { placeholder: "Library name", size: "20" }), "newLibrary");
  const newLibField = el("label", { class: "field" }, "New library", newLib);
  const sync = () => { newLibField.hidden = libSel.value !== "new"; };
  libSel.addEventListener("change", sync);
  sync();
  const source = el("input", { size: "32", readonly: true, value: importForm.source || "(all of OneDrive)" });
  const browser = el("div", { class: "browser" });
  const showBrowser = async (path) => {
    importForm.browsing = true;
    importForm.browsePath = path;
    browser.replaceChildren(el("p", { class: "muted small", text: "Loading folders…" }));
    try {
      const r = folderCache.get(path) || await api(`/admin/import/onedrive/folders${qs({ path })}`);
      folderCache.set(path, r);
      const crumbs = [["OneDrive", ""]];
      let acc = "";
      for (const part of (r.path ? r.path.split("/") : [])) { acc = acc ? `${acc}/${part}` : part; crumbs.push([part, acc]); }
      browser.replaceChildren(
        el("div", { class: "crumbs" }, crumbs.map(([name, p], i) => [i ? " / " : "", el("a", { href: "#", onclick: (e) => { e.preventDefault(); showBrowser(p); }, text: name })])),
        el("ul", { class: "folders" }, r.folders.length ? r.folders.map((f) => el("li", {},
          el("a", { href: "#", onclick: (e) => { e.preventDefault(); showBrowser(f.path); }, text: f.name })))
          : el("li", { class: "muted", text: "No folders inside." })),
        el("p", {}, button(`Use ${r.path ? `“${r.path}”` : "all of OneDrive"}`, "info small", () => {
          importForm.source = r.path;
          importForm.browsing = false;
          source.value = r.path || "(all of OneDrive)";
          browser.replaceChildren();
        }), " ", button("Close", "plain small", () => { importForm.browsing = false; browser.replaceChildren(); })));
    } catch (e) {
      if (!(e instanceof SignedOut)) browser.replaceChildren(el("p", { class: "error-text", text: `Could not list OneDrive: ${e.message}` }));
    }
  };
  if (importForm.browsing) showBrowser(importForm.browsePath);
  const target = bound(el("input", { size: "20" }), "target");
  const batch = bound(el("input", { type: "number", min: "1", max: "2000", step: "1", size: "6" }), "batch");
  const bw = bound(el("input", { type: "number", min: "0", step: "1", size: "6" }), "bw");
  const only = bound(el("input", { type: "checkbox" }), "onlyMedia");
  const wait = bound(el("input", { type: "checkbox" }), "waitIndex");
  return panel("New import", body(
    el("div", { class: "filter" },
      el("label", { class: "field" }, "OneDrive folder", el("span", { class: "toggle" }, source,
        button("Choose…", "plain small", () => showBrowser(importForm.source)))),
      el("label", { class: "field" }, "Into library", libSel), newLibField,
      el("label", { class: "field" }, "Folder in the library", target),
      el("label", { class: "field" }, "Batch size (GB)", batch),
      el("label", { class: "field" }, "Speed limit (MB/s, 0 = none)", bw)),
    browser,
    el("p", { class: "chips" },
      el("label", { class: "toggle" }, only, "Only photos and videos (leave the other files in OneDrive)"),
      el("label", { class: "toggle" }, wait, "Wait until each batch is indexed before the next")),
    el("p", { class: "muted small", text: "Each batch is downloaded, checked against OneDrive's checksums, uploaded into your library with every file's own date, checked again, then deleted from the staging disk. You can pause, resume or cancel at any time." }),
    el("p", {}, button("Start import", "", () => act("Import asked: the worker starts it within a few seconds", () => api("/admin/import/runs", { body: {
      source: importForm.source, repo_id: importForm.repo === "new" ? null : importForm.repo,
      new_library: importForm.repo === "new" ? importForm.newLibrary : null, target: importForm.target || "/",
      batch_gb: Number(importForm.batch) || 100, bwlimit_mb: Number(importForm.bw) || 0,
      only_media: importForm.onlyMedia, wait_index: importForm.waitIndex,
    } }))))));
}

function activeRun(r) {
  const parts = [];
  const p = r.progress || {};
  const done = r.done_bytes || 0;
  const rows = [
    ["State", runPill(r)],
    ["From", r.source ? `OneDrive/${r.source}` : "all of OneDrive"],
    ["To", `${r.repo_name}${r.target !== "/" ? r.target : ""}`],
    ["Now", r.step || "–"],
    ["Files", r.files ? `${num(r.files)} files, ${bytes(r.bytes)}, in ${num(r.batches.length)} batches` : "listing…"],
    ["Options", [`batches of ${bytes(r.batch_bytes)}`, r.only_media ? "photos and videos only" : "every file",
      r.wait_index ? "waits for indexing" : "does not wait for indexing", r.bwlimit_mb ? `${r.bwlimit_mb} MB/s at most` : null,
      r.allow_new_dates ? "goes on without dates" : null].filter(Boolean).join(" · ")],
  ];
  if (r.skip_folders && r.skip_folders.length) rows.push(["Left out", r.skip_folders.join(" · ")]);
  const meters = [];
  if (r.bytes) meters.push(meter("All of it", done, r.bytes, `${bytes(done)} of ${bytes(r.bytes)} in Seafile`));
  if (p.step === "download" && p.total) {
    meters.push(meter(`Batch ${p.batch}: download`, p.bytes || 0, p.total,
      `${bytes(p.bytes || 0)} of ${bytes(p.total)}${p.speed ? ` · ${bytes(p.speed)}/s` : ""}${p.eta ? ` · ${dur(p.eta)} left` : ""}`));
  } else if (p.step === "upload" && p.total_files) {
    meters.push(meter(`Batch ${p.batch}: upload`, p.files || 0, p.total_files,
      `${num(p.files)} of ${num(p.total_files)} files${p.speed ? ` · ${bytes(p.speed)}/s` : ""}`));
  } else if (p.step === "index") {
    rows.push(["Indexing", `${num(p.waiting)} files of batch ${p.batch} still to index`]);
  }
  const actions = [];
  const live = r.status === "running" || r.status === "planning";
  if (live && r.want === "run") {
    actions.push(button("Pause", "warning", () => runAct(r.id, "pause", "Pausing: the current file finishes first")));
    actions.push(r.pause_after_batch
      ? button("Keep going after this batch", "plain", () => runAct(r.id, "keep_going", "It keeps going after this batch"))
      : button("Pause after this batch", "info", () => runAct(r.id, "pause_after_batch", "It pauses when this batch is done")));
  }
  if (r.status === "paused" && r.want !== "run") {
    if (r.error && r.error.includes("did not keep the file's date")) {
      actions.push(button("Go on without dates", "warning", () => runAct(r.id, "allow_new_dates", "Going on: files without a date inside get the upload day",
        "Go on even though Seafile does not keep the files' dates? Photos with a date inside the file are not affected.")));
    }
    if (r.unreadable && r.unreadable.length) {
      actions.push(button("Leave these folders out", "warning", () => runAct(r.id, "skip_unreadable",
        "Listing OneDrive again without those folders",
        `Leave these folders out of the import? Nothing in them is copied:\n\n${r.unreadable.join("\n")}`)));
    }
    actions.push(button("Resume", "", () => runAct(r.id, "resume", "Resuming: the worker starts it within a few seconds")));
  }
  if (r.failed.length && r.status === "paused") {
    actions.push(button("Retry failed files", "info", () => runAct(r.id, "retry_failed", "The failed files are tried again")));
    actions.push(button("Skip failed files", "warning", () => runAct(r.id, "skip_failed", "The failed files are left in OneDrive",
      "Skip the failed files? They stay in OneDrive and are not copied.")));
  }
  if (r.want !== "cancel") {
    actions.push(button("Cancel import", "danger", () => runAct(r.id, "cancel", "Cancelling",
      "Cancel this import? The staging copy is deleted. Files already in Seafile stay there; OneDrive is untouched.")));
  }
  parts.push(panel(`Import ${r.id}`, body(
    r.error ? el("div", { class: "banner" }, r.error) : null,
    r.unreadable && r.unreadable.length ? el("div", {},
      el("p", { class: "muted", text: "Folders OneDrive would not list:" }),
      el("ul", {}, r.unreadable.map((f) => el("li", { text: `OneDrive/${r.source ? r.source + "/" : ""}${f}` })))) : null,
    el("div", { class: "cols" }, kv(rows), el("div", {}, meters)),
    el("div", { class: "mass flat" }, actions))));
  parts.push(panel("Batches", flush(table(
    [{ label: "Batch", num: true }, { label: "Files", num: true }, { label: "Size", num: true }, { label: "State" },
      { label: "In Seafile", num: true }, { label: "Started", num: true }, { label: "Took", num: true }, { label: "Problem", err: true }],
    r.batches.map((b) => {
      const [lvl, word] = BATCH_STATE[b.status] || ["neutral", b.status];
      return [b.n, num(b.files), bytes(b.bytes), pill(lvl, word), b.status === "planned" ? "" : `${num(b.uploaded)} of ${num(b.files)}`,
        when(b.started_at), b.finished_at && b.started_at ? dur(b.finished_at - b.started_at) : (b.started_at ? `${dur(nowS() - b.started_at)} so far` : ""),
        b.error || ""];
    }), "The batches appear once OneDrive is listed."))));
  if (r.failed.length) {
    parts.push(panel(`${num(r.counts.error || 0)} files failed`, flush(table(
      [{ label: "Batch", num: true }, { label: "File", wrap: true }, { label: "Size", num: true }, { label: "Problem", err: true }],
      r.failed.map((f) => [f.batch, f.path, bytes(f.size), f.error || ""])))));
  }
  parts.push(panel("Log", flush(table([{ label: "When", num: true }, { label: "What", wrap: true }],
    r.log.map((e) => [when(e.at), e.level === "warning" || e.level === "error" ? el("span", { class: "error-text", text: e.msg }) : e.msg]),
    "Nothing yet."))));
  return parts;
}

// Settings ---------------------------------------------------------------------------------------------
VIEWS.settings = {
  title: "Settings", auto: false,
  async load(p) {
    const d = await api("/admin/settings");
    const q = (p.q || "").toLowerCase();
    const rows = d.settings.filter((s) => !q || s.env.toLowerCase().includes(q) || String(s.value).toLowerCase().includes(q));
    const show = (v) => (Array.isArray(v) ? v.join(", ") || "(none)" : v === null ? "(not set)" : typeof v === "boolean" ? (v ? "on" : "off") : String(v));
    return [filterBar([["Filter", el("input", { name: "q", value: p.q || "", placeholder: "Name or value", size: "28" })]], p, (x) => go("settings", x)),
      panel(`${rows.length} settings`, flush(table([{ label: "Variable" }, { label: "Value", wrap: true }],
        rows.map((s) => [el("code", { text: s.env }), show(s.value)]), "No setting matches.")),
      ), el("p", { class: "muted small", text: "As the API container sees them. Secrets show only whether they are set. Change them in .env and restart the containers." })];
  },
};

// -- routing, loading and signing in ------------------------------------------------------------------------

let statusPromise = null;
async function status() {
  // Several parts of one refresh share one answer.
  if (!statusPromise) statusPromise = api("/admin/status").finally(() => setTimeout(() => { statusPromise = null; }, 1000));
  const d = await statusPromise;
  lastStatus = d;
  counts(d);
  return d;
}

function counts(d) {
  const set = (id, n, alert) => { const c = $(id); c.textContent = n ? num(n) : ""; c.classList.toggle("alert", !!alert); };
  const w = d.worker, c = d.curator;
  set("count-worker", sumPending(w.queue), Object.values(w.queue).some((q) => q.error));
  set("count-curator", sumPending(c.queue), Object.values(c.queue).some((q) => q.error));
  set("count-videos", (w.renders.pending || 0) + (w.renders.running || 0), w.renders.error);
}

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  const [name, arg] = (path || "dashboard").split("/");
  const params = Object.fromEntries(new URLSearchParams(query || ""));
  return { name: VIEWS[name] ? name : "dashboard", arg, params };
}

function setTitle(t) { $("page-title").textContent = t; document.title = `${t} · OrangeDrive admin`; }

async function render(scrollTop) {
  if (busy) return;
  const { name, arg, params } = parseHash();
  const view = VIEWS[name];
  const fresh = !current || current.key !== location.hash;
  current = { key: location.hash, name, auto: view.auto };
  for (const a of $("nav").querySelectorAll("a")) {
    const on = a.dataset.view === name || (name === "photo" && a.dataset.view === "photos");
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (fresh) setTitle(view.title);
  $("auto").parentElement.hidden = !view.auto;
  busy = true;
  try {
    const parts = await view.load(params, arg);
    if (current.key !== location.hash) return;      // moved on meanwhile
    // Keep the open "show as a table" boxes and the scroll position across refreshes.
    const open = [...$("view").querySelectorAll("details")].map((d) => d.open);
    $("view").replaceChildren(...parts.filter(Boolean));
    if (!fresh) [...$("view").querySelectorAll("details")].forEach((d, i) => { if (open[i]) d.open = true; });
    if (fresh && scrollTop) window.scrollTo(0, 0);
    $("updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (e) {
    if (!(e instanceof SignedOut)) {
      if (e.status === 403 && !me) { showLogin(e.message); return; }
      $("view").replaceChildren(el("div", { class: "banner" }, `Could not load this page: ${e.message}`));
    }
  } finally {
    busy = false;
    schedule();
  }
}

function refreshNow() { stop(); render(false); }
function stop() { if (timer) { clearTimeout(timer); timer = null; } }
function schedule() {
  stop();
  if ($("auto").checked && token() && !document.hidden && current && current.auto) {
    timer = setTimeout(() => {
      // Never rebuild the page under someone typing in a field or with a menu open.
      const a = document.activeElement;
      if (a && (a.tagName === "INPUT" && a.type !== "checkbox" || a.tagName === "SELECT" || a.tagName === "TEXTAREA") && $("view").contains(a)) { schedule(); return; }
      render(false);
    }, REFRESH_MS);
  }
}

function showLogin(msg) {
  stop();
  me = null;
  $("app").hidden = true;
  $("login-screen").hidden = false;
  $("login-error").textContent = msg || "";
}

async function start() {
  if (!token()) { showLogin(); return; }
  try {
    me = await api("/admin/me");
  } catch (e) {
    if (e instanceof SignedOut) return;
    if (e.status === 403 || e.status === 404) sessionStorage.removeItem(TOKEN_KEY);
    showLogin(e.message);
    return;
  }
  $("login-screen").hidden = true;
  $("app").hidden = false;
  $("who").textContent = `Signed in as ${me.email}${me.content === "all" ? " · sees every user's photos" : ""}`;
  status().catch(() => {});      // the menu's counts
  render(true);
}

async function signIn(evt) {
  evt.preventDefault();
  const f = evt.target;
  const body = { username: f.username.value.trim(), password: f.password.value };
  if (f.otp.value.trim()) body.otp = f.otp.value.trim();
  $("login-error").textContent = "";
  const btn = f.querySelector("button");
  btn.disabled = true;
  try {
    const r = await fetch(`${API}/auth/login`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({}));
    if (r.status === 401 && data.detail === "otp_required") {
      $("otp-row").hidden = false;
      f.otp.focus();
      $("login-error").textContent = "Enter the code from your authenticator app.";
      return;
    }
    if (!r.ok || !data.token) {
      $("login-error").textContent = data.detail ? String(data.detail) : `Sign-in failed (${r.status}).`;
      return;
    }
    sessionStorage.setItem(TOKEN_KEY, data.token);
    f.password.value = "";
    f.otp.value = "";
    start();
  } catch (e) {
    $("login-error").textContent = "Cannot reach the service.";
  } finally {
    btn.disabled = false;
  }
}

// Installable app (PWA) -------------------------------------------------------------------------------
// Chrome and Edge offer the install prompt (beforeinstallprompt) only over HTTPS; Safari on iPhone
// installs through Share -> Add to Home Screen. The button hides once the console runs installed.
let installPrompt = null;
const standalone = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const isIOS = () => /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

function showInstall() {
  document.querySelectorAll("[data-install]").forEach((b) => { b.hidden = standalone(); });
}

async function install() {
  if (installPrompt) {
    installPrompt.prompt();
    const { outcome } = await installPrompt.userChoice;
    installPrompt = null;
    if (outcome === "accepted") toast("Installed: open OrangeDrive admin from your apps");
    showInstall();
    return;
  }
  if (!window.isSecureContext) {
    toast("Installing needs HTTPS: open the console at its https:// address (Tailscale HTTPS or Caddy) and try again", true);
  } else if (isIOS()) {
    toast("On iPhone or iPad: tap Share, then Add to Home Screen");
  } else {
    toast("Use the browser menu: Install OrangeDrive admin (or Apps → Install this site as an app)");
  }
}

function setupInstall() {
  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("sw.js", { scope: "./" }).catch(() => {});
  }
  window.addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); installPrompt = e; showInstall(); });
  window.addEventListener("appinstalled", () => { installPrompt = null; showInstall(); });
  matchMedia("(display-mode: standalone)").addEventListener("change", showInstall);
  document.querySelectorAll("[data-install]").forEach((b) => b.addEventListener("click", install));
  showInstall();
}

document.addEventListener("DOMContentLoaded", () => {
  setupInstall();
  $("login-form").addEventListener("submit", signIn);
  $("refresh").addEventListener("click", refreshNow);
  $("auto").addEventListener("change", schedule);
  // Forget the token in this tab only: the apps and the worker keep working.
  $("signout").addEventListener("click", () => { sessionStorage.removeItem(TOKEN_KEY); showLogin("Signed out."); });
  window.addEventListener("hashchange", () => { busy = false; render(true); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden && current) render(false); else stop(); });
  start();
});

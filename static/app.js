/* webhook-inspector dashboard
   Plain DOM + fetch + one WebSocket. No framework, no build step. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  events: [],
  rules: [],
  buckets: [],
  bucket: null,          // null = all
  method: "",
  status: "",
  q: "",
  selected: null,        // event id
  tab: "body",
  spark: [],
  drafts: {},            // event id -> replay draft
  seen: new Set(),       // ids already rendered (for the slide-in animation)
  lastDetailKey: null,
};

const MAX_EVENTS = 400;
const DETAIL_HEADERS_SKIP = new Set([
  "host", "content-length", "accept-encoding", "connection",
]);

/* ------------------------------------------------------------------ utils */

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));

function timeAgo(ts) {
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (secs < 1) return "now";
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  return `${Math.floor(secs / 86400)}d ago`;
}

function statusClass(code) {
  const hundred = Math.floor(code / 100);
  return hundred >= 2 && hundred <= 5 ? `s${hundred}` : "s0";
}

function latencyClass(ms) {
  if (ms > 1000) return "very-slow";
  if (ms > 250) return "slow";
  return "";
}

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} kB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

let toastTimer;
function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("error", isError);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "content-type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch { /* not json */ }
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

/* --------------------------------------------------------------- rendering */

function renderBuckets() {
  const total = state.buckets.reduce((sum, b) => sum + b.events, 0);
  const rows = [
    `<button class="bucket-row ${state.bucket === null ? "active" : ""}" data-bucket="">
       <span>All requests</span><span class="count">${total}</span>
     </button>`,
    ...state.buckets.map((b) => `
      <button class="bucket-row ${state.bucket === b.bucket ? "active" : ""}" data-bucket="${esc(b.bucket)}">
        <span>${esc(b.bucket)}</span><span class="count">${b.events}</span>
      </button>`),
  ];
  $("#bucket-list").innerHTML = rows.join("");
}

function renderRules() {
  const rules = state.rules;
  if (!rules.length) {
    $("#rule-list").innerHTML = `
      <div class="empty" style="padding:24px 16px">
        No mock rules yet.<br />
        Add one to fake a response instead of the default <code>{"ok":true}</code>.
      </div>`;
    return;
  }
  $("#rule-list").innerHTML = rules.map((rule) => `
    <div class="rule ${rule.enabled ? "" : "disabled"}">
      <div class="rule-top">
        <button class="switch ${rule.enabled ? "on" : ""}" data-rule-toggle="${rule.id}"
                title="${rule.enabled ? "Disable" : "Enable"}"></button>
        <span class="method-badge">${esc(rule.method === "*" ? "ANY" : rule.method)}</span>
        <span class="rule-path" title="${esc(rule.path_pattern)}">${esc(rule.path_pattern)}</span>
        <div class="rule-actions">
          <button class="ghost" data-rule-delete="${rule.id}" title="Delete">✕</button>
        </div>
      </div>
      <div class="rule-meta">
        <span>${esc(rule.bucket)}</span>
        <span class="status ${statusClass(rule.status)}">${rule.status}</span>
        ${rule.latency_ms ? `<span>+${rule.latency_ms}ms</span>` : ""}
        ${rule.failure_rate ? `<span style="color:var(--red)">${rule.failure_rate}% fail</span>` : ""}
      </div>
    </div>`).join("");
}

function visibleEvents() {
  const q = state.q.trim().toLowerCase();
  return state.events.filter((ev) => {
    if (state.method && ev.method !== state.method) return false;
    if (state.status) {
      const bucketHundred = Math.floor(ev.status / 100);
      if (`${bucketHundred}xx` !== state.status) return false;
    }
    if (q) {
      const haystack = [ev.path, ev.bucket, ev.body, JSON.stringify(ev.headers)].join(" ").toLowerCase();
      if (!haystack.includes(q)) return false;
    }
    return true;
  });
}

function renderStream() {
  const events = visibleEvents();
  const stream = $("#stream");
  // Rebuilding the list would jump to the top, so remember where we were.
  const prevTop = stream.scrollTop;
  const prevHeight = stream.scrollHeight;

  if (!events.length) {
    stream.innerHTML = `
      <div class="empty">
        Nothing captured yet.<br /><br />
        Send something to<br />
        <code>${esc(location.origin)}/hook/demo/hello</code><br /><br />
        or hit <strong>Simulate traffic</strong>.
      </div>`;
  } else {
    stream.innerHTML = events.map((ev, index) => {
      const fresh = !state.seen.has(ev.id);
      state.seen.add(ev.id);
      return `
        <div class="event ${ev.id === state.selected ? "selected" : ""} ${fresh ? "new" : ""}"
             data-id="${ev.id}" data-index="${index}">
          <span class="method ${esc(ev.method)}">${esc(ev.method)}</span>
          <div class="event-main">
            <div class="event-path">${ev.path.startsWith("http") ? "" : `<span class="bucket">/${esc(ev.bucket)}</span>`}${esc(ev.path)}</div>
            <div class="event-sub">
              <span>${esc(ev.source)}</span>
              <span>${fmtBytes(ev.size)}</span>
              <span>${timeAgo(ev.created_at)}</span>
            </div>
          </div>
          <div class="event-right">
            <span class="status ${statusClass(ev.status)}">${ev.status}</span>
            <span class="ms ${latencyClass(ev.duration_ms)}">${ev.duration_ms.toFixed(0)} ms</span>
          </div>
        </div>`;
    }).join("");
  }

  // Keep the viewport anchored when rows are prepended while scrolled down.
  if (prevTop > 0) {
    stream.scrollTop = prevTop + (stream.scrollHeight - prevHeight);
  }

  $("#stream-count").textContent = `${events.length} req`;
  drawSpark();
}

function drawSpark() {
  const canvas = $("#spark");
  const cssWidth = canvas.clientWidth || 600;
  const height = 26;
  const dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(cssWidth * dpr)) {
    canvas.width = Math.round(cssWidth * dpr);
    canvas.height = Math.round(height * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssWidth, height);

  const points = state.spark.slice(-90);
  if (!points.length) return;

  const max = Math.max(50, ...points);
  const barWidth = cssWidth / 90;
  const offset = cssWidth - points.length * barWidth;

  points.forEach((ms, i) => {
    const barHeight = Math.max(1, (Math.min(ms, max) / max) * (height - 3));
    ctx.fillStyle = ms > 1000 ? "#f85149" : ms > 250 ? "#d29922" : "#33518f";
    ctx.fillRect(offset + i * barWidth, height - barHeight, Math.max(1, barWidth - 1), barHeight);
  });
}

function currentEvent() {
  return state.events.find((ev) => ev.id === state.selected) || null;
}

function renderDetail(force = false) {
  const ev = currentEvent();
  const body = $("#detail-body");

  if (!ev) {
    $("#tabs").style.visibility = "hidden";
    body.innerHTML = `<div class="empty">Select a request to inspect it.</div>`;
    state.lastDetailKey = null;
    return;
  }
  $("#tabs").style.visibility = "visible";

  const key = `${ev.id}:${state.tab}`;
  if (!force && key === state.lastDetailKey) return;
  state.lastDetailKey = key;

  if (state.tab === "body") body.innerHTML = renderBodyTab(ev);
  else if (state.tab === "headers") body.innerHTML = renderHeadersTab(ev);
  else if (state.tab === "query") body.innerHTML = renderQueryTab(ev);
  else if (state.tab === "curl") body.innerHTML = renderCurlTab(ev);
  else if (state.tab === "replay") body.innerHTML = renderReplayTab(ev);
}

function detailHeader(ev) {
  return `
    <div class="detail-head">
      <span class="method ${esc(ev.method)}">${esc(ev.method)}</span>
      <span class="url">${esc(ev.path)}${ev.query ? "?" + esc(ev.query) : ""}</span>
      <span class="status ${statusClass(ev.status)}">${ev.status}</span>
      <span class="chip">${ev.duration_ms.toFixed(0)} ms</span>
      <span class="chip">${fmtBytes(ev.size)}</span>
    </div>`;
}

function renderBodyTab(ev) {
  let pretty = ev.body || "";
  let isJson = false;
  if (pretty && !pretty.startsWith("base64:")) {
    try {
      pretty = JSON.stringify(JSON.parse(pretty), null, 2);
      isJson = true;
    } catch { /* not json, leave it */ }
  }

  const header = detailHeader(ev);
  if (!ev.body) {
    return `${header}<div class="hint">This request had an empty body.</div>`;
  }
  if (ev.body.startsWith("base64:")) {
    return `${header}<div class="hint">Binary body (${fmtBytes(revBytes(ev))}), shown as base64 below.</div>
      <pre class="code raw">${esc(ev.body.slice(7))}</pre>`;
  }

  return `${header}
    <div class="copy-row">
      ${isJson ? `<button class="ghost" data-toggle-raw="1">${state.rawBody ? "pretty" : "raw"}</button>` : ""}
      <button class="ghost" data-copy-body="1">copy body</button>
    </div>
    <pre class="code ${state.rawBody ? "raw" : ""}" id="body-pre">${esc(state.rawBody ? ev.body : pretty)}</pre>`;
}

// good enough estimate for the binary note
function revBytes(ev) {
  const raw = ev.body.slice(7);
  return Math.floor((raw.length * 3) / 4);
}

function renderHeadersTab(ev) {
  const entries = Object.entries(ev.headers);
  const rows = entries.length
    ? entries.map(([k, v]) => `<div>${esc(k)}</div><div>${esc(v)}</div>`).join("")
    : `<div>—</div><div>no headers</div>`;
  return `${detailHeader(ev)}<div class="kv">${rows}</div>`;
}

function renderQueryTab(ev) {
  const params = new URLSearchParams(ev.query || "");
  const entries = [...params.entries()];
  const content = entries.length
    ? `<div class="kv">${entries.map(([k, v]) => `<div>${esc(k)}</div><div>${esc(v)}</div>`).join("")}</div>`
    : `<div class="hint">No query parameters on this request.</div>`;
  return `${detailHeader(ev)}${content}`;
}

function absoluteUrl(ev) {
  return ev.path.startsWith("http") ? ev.path : `${location.origin}${ev.path}`;
}

function toCurl(ev) {
  const url = `${absoluteUrl(ev)}${ev.query ? "?" + ev.query : ""}`;
  const parts = [`curl -X ${ev.method} '${url}'`];
  for (const [key, value] of Object.entries(ev.headers)) {
    if (DETAIL_HEADERS_SKIP.has(key.toLowerCase())) continue;
    parts.push(`  -H '${key}: ${String(value).replace(/'/g, "'\\''")}'`);
  }
  if (ev.body && !ev.body.startsWith("base64:")) {
    parts.push(`  --data-raw '${ev.body.replace(/'/g, "'\\''")}'`);
  }
  return parts.join(" \\\n");
}

function toFetch(ev) {
  const url = `${absoluteUrl(ev)}${ev.query ? "?" + ev.query : ""}`;
  const headers = {};
  for (const [key, value] of Object.entries(ev.headers)) {
    if (DETAIL_HEADERS_SKIP.has(key.toLowerCase())) continue;
    headers[key] = value;
  }
  const options = { method: ev.method, headers };
  if (ev.body && !ev.body.startsWith("base64:")) options.body = ev.body;
  return `await fetch(${JSON.stringify(url)}, ${JSON.stringify(options, null, 2)});`;
}

function renderCurlTab(ev) {
  return `${detailHeader(ev)}
    <div class="subhead"><span>shell</span>
      <button class="ghost" data-copy-curl="1">copy</button></div>
    <pre class="code raw">${esc(toCurl(ev))}</pre>
    <div class="subhead"><span>javascript</span>
      <button class="ghost" data-copy-fetch="1">copy</button></div>
    <pre class="code raw">${esc(toFetch(ev))}</pre>`;
}

function defaultDraft(ev) {
  return {
    method: ev.method,
    url: `${absoluteUrl(ev)}${ev.query ? "?" + ev.query : ""}`,
    headers: JSON.stringify(
      Object.fromEntries(Object.entries(ev.headers).filter(([k]) => !DETAIL_HEADERS_SKIP.has(k.toLowerCase()))),
      null, 2
    ),
    body: ev.body && !ev.body.startsWith("base64:") ? ev.body : "",
  };
}

function renderReplayTab(ev) {
  const draft = state.drafts[ev.id] || (state.drafts[ev.id] = defaultDraft(ev));
  return `${detailHeader(ev)}
    <div class="copy-row">
      <button class="ghost" data-replay-reset="${ev.id}">reset from request</button>
    </div>
    <div class="replay-form">
      <div class="field-row">
        <div class="field" style="flex:0 0 110px">
          <label>Method</label>
          <select id="rp-method">
            ${["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) =>
              `<option ${m === draft.method ? "selected" : ""}>${m}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label>Target URL</label>
          <input id="rp-url" value="${esc(draft.url)}" spellcheck="false" />
        </div>
      </div>
      <div class="field">
        <label>Headers (JSON)</label>
        <textarea id="rp-headers" spellcheck="false">${esc(draft.headers)}</textarea>
      </div>
      <div class="field">
        <label>Body</label>
        <textarea id="rp-body" spellcheck="false">${esc(draft.body)}</textarea>
      </div>
      <div style="display:flex;gap:8px;justify-content:flex-end">
        <button class="primary" id="rp-send">Send request</button>
      </div>
      <div class="replay-out" id="rp-out"></div>
    </div>`;
}

/* ------------------------------------------------------------------ events */

async function loadEvents() {
  const params = new URLSearchParams({ limit: "400" });
  if (state.bucket) params.set("bucket", state.bucket);
  const data = await api(`/api/events?${params}`);
  state.events = data.events;
  state.buckets = data.buckets;
  state.spark = data.events.slice().reverse().map((ev) => ev.duration_ms);
  state.seen = new Set(data.events.map((ev) => ev.id));
  renderBuckets();
  renderStream();
  renderDetail(true);
}

async function loadRules() {
  const data = await api("/api/rules");
  state.rules = data.rules;
  renderRules();
}

function onIncoming(ev) {
  if (state.bucket && ev.bucket !== state.bucket) return;

  state.events.unshift(ev);
  if (state.events.length > MAX_EVENTS) state.events.length = MAX_EVENTS;
  state.spark.push(ev.duration_ms);
  if (state.spark.length > 200) state.spark.shift();

  const bucket = state.buckets.find((b) => b.bucket === ev.bucket);
  if (bucket) {
    bucket.events += 1;
    bucket.last_seen = ev.created_at;
  } else {
    state.buckets.unshift({ bucket: ev.bucket, events: 1, last_seen: ev.created_at });
  }

  renderBuckets();
  renderStream();
  if (!state.selected) selectEvent(ev.id);
}

function selectEvent(id, rerender = true) {
  state.selected = id;
  state.lastDetailKey = null;
  if (rerender) {
    renderStream();
    renderDetail(true);
  }
}

/* ----------------------------------------------------------------- actions */

async function sendReplay() {
  const ev = currentEvent();
  if (!ev) return;
  const draft = state.drafts[ev.id];
  if (!draft || !$("#rp-method")) return;
  draft.method = $("#rp-method").value;
  draft.url = $("#rp-url").value.trim();
  draft.headers = $("#rp-headers").value;
  draft.body = $("#rp-body").value;

  let headers = {};
  try {
    headers = draft.headers.trim() ? JSON.parse(draft.headers) : {};
  } catch {
    toast("Headers must be valid JSON", true);
    return;
  }
  if (!draft.url) {
    toast("Target URL is required", true);
    return;
  }

  const button = $("#rp-send");
  button.disabled = true;
  button.textContent = "Sending…";
  try {
    const result = await api("/api/replay", {
      method: "POST",
      body: JSON.stringify({ method: draft.method, url: draft.url, headers, body: draft.body }),
    });
    const out = $("#rp-out");
    if (out) {
      out.innerHTML = `
        <div class="replay-status">
          <span class="status ${statusClass(result.status)}">${result.status}</span>
          <span>${result.duration_ms} ms</span>
          <span class="chip">${fmtBytes(result.body.length)}</span>
        </div>
        <pre class="code">${esc(result.body || "(empty body)")}</pre>`;
    }
  } catch (err) {
    toast(`Replay failed: ${err.message}`, true);
  } finally {
    button.disabled = false;
    button.textContent = "Send request";
  }
}

async function toggleRule(id) {
  const rule = state.rules.find((r) => r.id === id);
  if (!rule) return;
  rule.enabled = !rule.enabled;
  renderRules();
  try {
    await api(`/api/rules/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled: rule.enabled }),
    });
  } catch (err) {
    rule.enabled = !rule.enabled;
    renderRules();
    toast(`Could not update rule: ${err.message}`, true);
  }
}

async function deleteRule(id) {
  if (!confirm("Delete this mock rule?")) return;
  try {
    await api(`/api/rules/${id}`, { method: "DELETE" });
    state.rules = state.rules.filter((r) => r.id !== id);
    renderRules();
    toast("Rule deleted");
  } catch (err) {
    toast(`Could not delete rule: ${err.message}`, true);
  }
}

async function saveRule(form) {
  const data = new FormData(form);
  let headers = {};
  try {
    headers = JSON.parse(data.get("headers") || "{}");
  } catch {
    toast("Response headers must be valid JSON", true);
    return false;
  }

  const payload = {
    bucket: (data.get("bucket") || "default").trim(),
    method: data.get("method") || "*",
    path_pattern: (data.get("path_pattern") || "*").trim(),
    status: Number(data.get("status") || 200),
    headers,
    body: data.get("body") || "",
    latency_ms: Number(data.get("latency_ms") || 0),
    failure_rate: Number(data.get("failure_rate") || 0),
  };

  try {
    const rule = await api("/api/rules", { method: "POST", body: JSON.stringify(payload) });
    state.rules.push(rule);
    renderRules();
    toast("Mock rule created");
    return true;
  } catch (err) {
    toast(`Could not save rule: ${err.message}`, true);
    return false;
  }
}

async function seedTraffic() {
  const button = $("#seed-btn");
  button.disabled = true;
  try {
    const result = await api("/api/seed?count=14", { method: "POST" });
    toast(`Generating ${result.created} simulated requests`);
  } catch (err) {
    toast(`Simulation failed: ${err.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function clearEvents() {
  const scope = state.bucket ? `the "${state.bucket}" bucket` : "every captured request";
  if (!confirm(`Delete ${scope}?`)) return;
  try {
    const params = state.bucket ? `?bucket=${encodeURIComponent(state.bucket)}` : "";
    const result = await api(`/api/events${params}`, { method: "DELETE" });
    state.selected = null;
    state.spark = [];
    state.seen.clear();
    await loadEvents();
    await loadRules();
    toast(`Deleted ${result.deleted} requests`);
  } catch (err) {
    toast(`Clear failed: ${err.message}`, true);
  }
}

/* -------------------------------------------------------------------- wire */

function connectSocket() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const conn = $("#conn");
  const ws = new WebSocket(`${proto}://${location.host}/ws`);

  ws.onopen = () => {
    attempts = 1;
    conn.className = "conn online";
    conn.querySelector("span").textContent = "live";
  };
  ws.onclose = () => {
    conn.className = "conn offline";
    conn.querySelector("span").textContent = "reconnecting";
    setTimeout(connectSocket, Math.min(8000, 800 * (attempts += 1)));
  };
  ws.onmessage = (message) => {
    try {
      const data = JSON.parse(message.data);
      if (data.type === "event") onIncoming(data.event);
    } catch { /* ignore malformed frames */ }
  };
  ws.onerror = () => ws.close();
}

let attempts = 1;

function bindEvents() {
  $("#bucket-list").addEventListener("click", (e) => {
    const button = e.target.closest("[data-bucket]");
    if (!button) return;
    const next = button.dataset.bucket || null;
    if (next === state.bucket) return;
    state.bucket = next;
    state.selected = null;
    loadEvents().catch((err) => toast(err.message, true));
  });

  $("#rule-list").addEventListener("click", (e) => {
    const toggle = e.target.closest("[data-rule-toggle]");
    if (toggle) return toggleRule(toggle.dataset.ruleToggle);
    const del = e.target.closest("[data-rule-delete]");
    if (del) return deleteRule(del.dataset.ruleDelete);
  });

  $("#stream").addEventListener("click", (e) => {
    const row = e.target.closest(".event");
    if (row) selectEvent(row.dataset.id);
  });

  $("#tabs").addEventListener("click", (e) => {
    const tab = e.target.closest("[data-tab]");
    if (!tab) return;
    $$(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    state.tab = tab.dataset.tab;
    renderDetail();
  });

  $("#detail-body").addEventListener("click", async (e) => {
    const copy = e.target.closest("[data-copy-body], [data-copy-curl], [data-copy-fetch]");
    if (copy) {
      const ev = currentEvent();
      if (!ev) return;
      const text = copy.dataset.copyBody ? ev.body
        : copy.dataset.copyCurl ? toCurl(ev)
        : toFetch(ev);
      try {
        await navigator.clipboard.writeText(text);
        toast("Copied to clipboard");
      } catch {
        toast("Clipboard unavailable in this browser", true);
      }
      return;
    }
    if (e.target.closest("[data-toggle-raw]")) {
      state.rawBody = !state.rawBody;
      renderDetail(true);
      return;
    }
    const reset = e.target.closest("[data-replay-reset]");
    if (reset) {
      const ev = currentEvent();
      if (ev) {
        state.drafts[ev.id] = defaultDraft(ev);
        renderDetail(true);
      }
      return;
    }
    if (e.target.closest("#rp-send")) sendReplay();
  });

  $("#search").addEventListener("input", debounce((e) => {
    state.q = e.target.value;
    renderStream();
  }, 120));

  $("#method-filter").addEventListener("change", (e) => {
    state.method = e.target.value;
    renderStream();
  });

  $("#status-filter").addEventListener("change", (e) => {
    state.status = e.target.value;
    renderStream();
  });

  $("#seed-btn").addEventListener("click", seedTraffic);
  $("#clear-btn").addEventListener("click", clearEvents);

  const dialog = $("#rule-dialog");
  $("#new-rule-btn").addEventListener("click", () => {
    const bucket = state.bucket || "default";
    $("#r-bucket").value = bucket;
    dialog.showModal();
  });
  $("#rule-cancel").addEventListener("click", () => dialog.close());
  $("#rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const saved = await saveRule(e.target);
    if (saved) dialog.close();
  });

  window.addEventListener("resize", drawSpark);
  document.addEventListener("keydown", (e) => {
    const tag = (document.activeElement?.tagName || "").toLowerCase();
    const typing = tag === "input" || tag === "textarea" || tag === "select";
    if (e.key === "/" && !typing) {
      e.preventDefault();
      $("#search").focus();
    }
    if (e.key === "Escape" && document.activeElement === $("#search")) {
      $("#search").blur();
    }
  });

  // keep "2m ago" labels fresh
  setInterval(() => { if (state.events.length) renderStream(); }, 30_000);
}

function debounce(fn, wait) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

async function boot() {
  bindEvents();
  connectSocket();
  try {
    await Promise.all([loadEvents(), loadRules()]);
  } catch (err) {
    toast(`Could not load: ${err.message}`, true);
  }
}

boot();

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
  editingRule: null,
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
  const row = (bucket, label, count, active) => `
    <div class="bucket-row ${active ? "active" : ""}">
      <button class="bucket-select" data-bucket="${esc(bucket)}">
        <span>${esc(label)}</span>
        <span class="count">${count}</span>
      </button>
      ${bucket ? `<button class="bucket-del" data-bucket-delete="${esc(bucket)}" title="Delete bucket">✕</button>` : ""}
    </div>`;

  $("#bucket-list").innerHTML = [
    row("", "All requests", total, state.bucket === null),
    ...state.buckets.map((b) => row(b.bucket, b.bucket, b.events, state.bucket === b.bucket)),
  ].join("");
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
          <button class="ghost" data-rule-edit="${rule.id}" title="Edit">✎</button>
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
  else if (state.tab === "diff") body.innerHTML = renderDiffTab(ev);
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
  if (ev.path.startsWith("http")) return ev.path;
  if (ev.source === "proxy") return `${location.origin}/proxy${ev.path}`;
  // Simulated events already store the full /hook/<bucket>/... path.
  if (ev.source === "simulated") return `${location.origin}${ev.path}`;
  return `${location.origin}/hook/${encodeURIComponent(ev.bucket)}${ev.path}`;
}

function shellQuote(text) {
  return "'" + String(text).replace(/'/g, "'\\''") + "'";
}

function toCurl(ev) {
  const url = `${absoluteUrl(ev)}${ev.query ? "?" + ev.query : ""}`;
  const method = /^[A-Z]+$/.test(ev.method) ? ev.method : "GET";
  const parts = [`curl -X ${method} ${shellQuote(url)}`];
  for (const [key, value] of Object.entries(ev.headers)) {
    if (DETAIL_HEADERS_SKIP.has(key.toLowerCase())) continue;
    parts.push(`  -H ${shellQuote(`${key}: ${value}`)}`);
  }
  if (ev.body && !ev.body.startsWith("base64:")) {
    parts.push(`  --data-raw ${shellQuote(ev.body)}`);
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

function findComparison(ev) {
  const index = state.events.findIndex((item) => item.id === ev.id);
  if (index === -1) return null;
  const older = state.events.slice(index + 1);
  const same = older.find(
    (item) => item.bucket === ev.bucket && item.method === ev.method && item.path === ev.path
  );
  if (same) return { event: same, exact: true };
  const nearest = older[0];
  return nearest ? { event: nearest, exact: false } : null;
}

function lineDiff(before, after) {
  const a = before.split("\n");
  const b = after.split("\n");
  if (a.length > 400 || b.length > 400) return null;

  const table = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      table[i][j] = a[i] === b[j]
        ? table[i + 1][j + 1] + 1
        : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }

  const ops = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      ops.push({ type: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (table[i + 1][j] >= table[i][j + 1]) {
      ops.push({ type: "del", text: a[i] });
      i += 1;
    } else {
      ops.push({ type: "add", text: b[j] });
      j += 1;
    }
  }
  while (i < a.length) ops.push({ type: "del", text: a[i++] });
  while (j < b.length) ops.push({ type: "add", text: b[j++] });
  return ops;
}

function headerDiffRows(before, after) {
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])].sort();
  return keys.map((key) => {
    const oldValue = before[key];
    const newValue = after[key];
    let state = "same";
    if (oldValue === undefined) state = "add";
    else if (newValue === undefined) state = "del";
    else if (oldValue !== newValue) state = "changed";
    return `
      <div class="diff-row ${state}">
        <span class="key">${esc(key)}</span>
        <span class="value">${oldValue === undefined ? "" : esc(oldValue)}</span>
        <span class="value">${newValue === undefined ? "" : esc(newValue)}</span>
      </div>`;
  }).join("");
}

function renderDiffTab(ev) {
  const comparison = findComparison(ev);
  if (!comparison) {
    return `${detailHeader(ev)}<div class="hint">Nothing older in the list to compare against.</div>`;
  }
  const other = comparison.event;

  const bodyHint = ev.body.startsWith("base64:") || other.body.startsWith("base64:");
  const identical = (ev.body || "") === (other.body || "");
  const ops = bodyHint || identical ? null : lineDiff(other.body || "", ev.body || "");
  const bodyHtml = bodyHint
    ? `<div class="hint">Binary bodies are not diffed.</div>`
    : identical
      ? `<div class="hint">Bodies are identical.</div>`
      : ops === null
        ? `<div class="hint">One of the bodies is over 400 lines; diff skipped.</div>`
        : ops.length
          ? `<pre class="code diff">${ops.map((op) => `<span class="${op.type}">${op.type === "add" ? "+" : op.type === "del" ? "-" : " "} ${esc(op.text) || " "}</span>`).join("\n")}</pre>`
          : `<div class="hint">Bodies are identical.</div>`;

  return `${detailHeader(ev)}
    <div class="hint">
      ${comparison.exact ? "Same method and path as" : "Nearest earlier request:"}
      <code>${esc(other.id)}</code> · ${esc(other.method)} ${esc(other.path)} · ${timeAgo(other.created_at)}
    </div>
    <div class="subhead"><span>headers</span><span style="color:var(--muted)">old → new</span></div>
    <div class="diff-kv">${headerDiffRows(other.headers, ev.headers)}</div>
    <div class="subhead"><span>body</span><span style="color:var(--muted)">old → new</span></div>
    ${bodyHtml}`;
}

function defaultDraft(ev) {  return {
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

let statsTimer;
async function loadStats() {
  try {
    const params = state.bucket ? `?bucket=${encodeURIComponent(state.bucket)}` : "";
    const stats = await api(`/api/stats${params}`);
    $("#stats").innerHTML = `
      <span><b>${stats.requests}</b> req/min</span>
      <span><b>${stats.average_ms}</b> ms avg</span>
      <span class="${stats.errors ? "bad" : ""}"><b>${stats.errors}</b> err</span>`;
  } catch { /* stats are decorative, don't spam toasts */ }
}

function scheduleStats() {
  clearTimeout(statsTimer);
  statsTimer = setTimeout(loadStats, 600);
}

function onIncoming(ev) {
  if (state.bucket && ev.bucket !== state.bucket) return;
  if (state.seen.has(ev.id)) return;
  state.seen.add(ev.id);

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
  scheduleStats();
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
      const headerLines = Object.entries(result.headers)
        .map(([key, value]) => `${key}: ${value}`)
        .join("\n");
      out.innerHTML = `
        <div class="replay-status">
          <span class="status ${statusClass(result.status)}">${result.status}</span>
          <span>${result.duration_ms} ms</span>
          <span class="chip">${fmtBytes(result.body.length)}</span>
        </div>
        <details class="replay-headers">
          <summary>${Object.keys(result.headers).length} response headers</summary>
          <pre class="code">${esc(headerLines)}</pre>
        </details>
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

async function deleteBucket(bucket) {
  if (!confirm(`Delete the "${bucket}" bucket, its requests and its rules?`)) return;
  try {
    await api(`/api/buckets/${encodeURIComponent(bucket)}`, { method: "DELETE" });
    if (state.bucket === bucket) state.bucket = null;
    state.selected = null;
    saveUiState();
    await loadEvents();
    await loadRules();
    toast(`Deleted bucket "${bucket}"`);
  } catch (err) {
    toast(`Could not delete bucket: ${err.message}`, true);
  }
}

function openRuleDialog(rule) {
  state.editingRule = rule ? rule.id : null;
  $("#rule-dialog-title").textContent = rule ? "Edit mock rule" : "New mock rule";
  $("#rule-save").textContent = rule ? "Save changes" : "Create rule";
  $("#r-bucket").value = rule ? rule.bucket : (state.bucket || "default");
  $("#r-method").value = rule ? rule.method : "*";
  $("#r-path").value = rule ? rule.path_pattern : "/*";
  $("#r-status").value = rule ? rule.status : 200;
  $("#r-latency").value = rule ? rule.latency_ms : 0;
  $("#r-fail").value = rule ? rule.failure_rate : 0;
  $("#r-headers").value = JSON.stringify(
    rule ? rule.headers : { "content-type": "application/json" }, null, 2
  );
  $("#r-body").value = rule ? rule.body : '{"ok": true}';
  $("#rule-dialog").showModal();
}

function exportEvents() {
  const params = state.bucket ? `?bucket=${encodeURIComponent(state.bucket)}` : "";
  window.location.href = `/api/export${params}`;
}

async function importFile(event) {
  const file = event.target.files[0];
  if (!file) return;
  try {
    const result = await api("/api/import", { method: "POST", body: await file.text() });
    await loadEvents();
    toast(`Imported ${result.created} requests${result.skipped ? `, skipped ${result.skipped}` : ""}`);
  } catch (err) {
    toast(`Import failed: ${err.message}`, true);
  } finally {
    event.target.value = "";
  }
}

const UI_KEY = "webhook-inspector-ui";

function saveUiState() {
  try {
    localStorage.setItem(UI_KEY, JSON.stringify({
      bucket: state.bucket,
      method: state.method,
      status: state.status,
      q: state.q,
    }));
  } catch { /* storage unavailable */ }
}

function loadUiState() {
  try {
    return JSON.parse(localStorage.getItem(UI_KEY) || "null");
  } catch {
    return null;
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
    if (state.editingRule) {
      const updated = await api(`/api/rules/${state.editingRule}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      const index = state.rules.findIndex((rule) => rule.id === state.editingRule);
      if (index >= 0) state.rules[index] = updated;
      toast("Rule updated");
    } else {
      const rule = await api("/api/rules", { method: "POST", body: JSON.stringify(payload) });
      state.rules.push(rule);
      toast("Mock rule created");
    }
    renderRules();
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
    if (state.bucket) {
      state.bucket = null;
      saveUiState();
    }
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
    if (socketOpenedBefore) {
      // Catch up on anything captured while the socket was down.
      loadEvents().catch(() => {});
      loadStats();
    }
    socketOpenedBefore = true;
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
let socketOpenedBefore = false;

function bindEvents() {
  $("#bucket-list").addEventListener("click", (e) => {
    const del = e.target.closest("[data-bucket-delete]");
    if (del) {
      deleteBucket(del.dataset.bucketDelete);
      return;
    }
    const button = e.target.closest("[data-bucket]");
    if (!button) return;
    const next = button.dataset.bucket || null;
    if (next === state.bucket) return;
    state.bucket = next;
    state.selected = null;
    saveUiState();
    loadEvents().catch((err) => toast(err.message, true));
    loadStats();
  });

  $("#rule-list").addEventListener("click", (e) => {
    const edit = e.target.closest("[data-rule-edit]");
    if (edit) {
      const rule = state.rules.find((r) => r.id === edit.dataset.ruleEdit);
      if (rule) openRuleDialog(rule);
      return;
    }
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
    saveUiState();
    renderStream();
  }, 120));

  $("#method-filter").addEventListener("change", (e) => {
    state.method = e.target.value;
    saveUiState();
    renderStream();
  });

  $("#status-filter").addEventListener("change", (e) => {
    state.status = e.target.value;
    saveUiState();
    renderStream();
  });

  $("#seed-btn").addEventListener("click", seedTraffic);
  $("#clear-btn").addEventListener("click", clearEvents);

  const dialog = $("#rule-dialog");
  $("#new-rule-btn").addEventListener("click", () => openRuleDialog(null));
  $("#rule-cancel").addEventListener("click", () => dialog.close());
  $("#rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const saved = await saveRule(e.target);
    if (saved) {
      state.editingRule = null;
      dialog.close();
    }
  });

  $("#export-btn").addEventListener("click", exportEvents);
  $("#import-btn").addEventListener("click", () => $("#import-file").click());
  $("#import-file").addEventListener("change", importFile);

  $("#copy-url-btn").addEventListener("click", async () => {
    const bucket = state.bucket || "default";
    const url = `${location.origin}/hook/${encodeURIComponent(bucket)}`;
    try {
      await navigator.clipboard.writeText(url);
      toast(`Copied ${url}`);
    } catch {
      toast("Clipboard unavailable in this browser", true);
    }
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
    if (!typing && (e.key === "j" || e.key === "k")) {
      const visible = visibleEvents();
      if (!visible.length) return;
      e.preventDefault();
      const index = visible.findIndex((ev) => ev.id === state.selected);
      const next = index === -1
        ? 0
        : e.key === "j"
          ? Math.min(visible.length - 1, index + 1)
          : Math.max(0, index - 1);
      selectEvent(visible[next].id);
      const row = $(`.event[data-id="${visible[next].id}"]`);
      if (row) row.scrollIntoView({ block: "nearest" });
    }
    if (!typing && e.key === "c") {
      const ev = currentEvent();
      if (!ev) return;
      navigator.clipboard.writeText(toCurl(ev))
        .then(() => toast("cURL copied"))
        .catch(() => toast("Clipboard unavailable", true));
    }
  });

  // keep "2m ago" labels fresh
  setInterval(() => { if (state.events.length) renderStream(); }, 30_000);
  setInterval(loadStats, 10_000);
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

  const saved = loadUiState();
  if (saved) {
    state.bucket = saved.bucket ?? null;
    state.method = saved.method || "";
    state.status = saved.status || "";
    state.q = saved.q || "";
    $("#method-filter").value = state.method;
    $("#status-filter").value = state.status;
    $("#search").value = state.q;
  }

  connectSocket();
  try {
    await Promise.all([loadEvents(), loadRules()]);
    await loadStats();
  } catch (err) {
    toast(`Could not load: ${err.message}`, true);
  }
}

boot();

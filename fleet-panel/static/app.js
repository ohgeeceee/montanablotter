"use strict";

const state = {
  me: null,
  nodes: [],
  selected: null,
  detail: null,
  tab: "metrics",
  taskKind: "",
  logsTimer: null,
};

const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const stateClass = (value) => {
  const v = String(value || "").toLowerCase();
  if (["active", "running", "online", "succeeded", "ok", "healthy", "ready", "working", "done"].includes(v)) return "ok";
  if (["failed", "inactive", "offline", "pending", "queued", "dispatched", "warning", "stale", "error", "blocked"].includes(v)) return "bad";
  if (["activating", "deactivating", "reloading", "running (queued)", "unknown"].includes(v)) return "warn";
  return "muted";
};
const pct = (value) => (typeof value === "number" && isFinite(value) ? Math.max(0, Math.min(100, value)) : null);
const bar = (label, value) => {
  const p = pct(value);
  if (p === null) return `<div class="bar"><span>${esc(label)}</span><span class="track"><span></span></span><span>—</span></div>`;
  const cls = p >= 90 ? "bad" : p >= 75 ? "warn" : "";
  return `<div class="bar"><span>${esc(label)}</span><span class="track"><span class="${cls}" style="width:${p.toFixed(1)}%"></span></span><span>${p.toFixed(0)}%</span></div>`;
};

async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { ...(options.headers || {}) };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (!["GET", "HEAD"].includes(method) && state.me?.csrf) headers["X-CSRF-Token"] = state.me.csrf;
  const response = await fetch(path, {
    ...options,
    method,
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    credentials: "same-origin",
  });
  if (response.status === 401) {
    showLogin();
    throw new Error("authentication required");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  $("login-error").textContent = "";
  state.me = null;
  state.selected = null;
  state.detail = null;
  if (state.logsTimer) clearInterval(state.logsTimer);
}

function showApp(me) {
  state.me = me;
  $("login").hidden = true;
  $("app").hidden = false;
  $("who").textContent = `${me.username} · ${me.role}`;
  $("login-pass").value = "";
  loadAll();
}

async function loginSubmit(event) {
  event.preventDefault();
  $("login-error").textContent = "";
  try {
    const data = await api("/api/login", { method: "POST", body: { username: $("login-user").value, password: $("login-pass").value } });
    state.me = { username: data.username, role: data.role, csrf: data.csrf };
    $("app").hidden = false;
    $("login").hidden = true;
    $("who").textContent = `${data.username} · ${data.role}`;
    await loadAll();
  } catch (error) {
    $("login-error").textContent = error.message;
  }
}

async function loadAll() {
  try {
    state.nodes = (await api("/api/nodes")).nodes;
    if (state.selected) await loadNode(true);
    if (!$("view-overview").hidden) renderNodes();
    if (!$("view-agents").hidden) renderAgents();
    if (!$("view-alerts").hidden) renderAlerts();
    if (!$("view-admin").hidden) renderAdmin();
  } catch (error) {
    if (!String(error.message).includes("authentication required")) console.error(error);
  }
}

function showView(name) {
  for (const id of ["overview", "node", "agents", "alerts", "admin"]) $("view-" + id).hidden = id !== name;
  document.querySelectorAll("#nav button").forEach((button) => button.classList.toggle("active", button.dataset.nav === name));
  if (name === "overview" && !state.selected) renderNodes();
  if (name === "agents") renderAgents();
  if (name === "alerts") renderAlerts();
  if (name === "admin") renderAdmin();
}

function setActiveTab(tab) {
  state.tab = tab;
  document.querySelectorAll("#node-tabs button").forEach((button) => button.classList.toggle("active", button.dataset.tab === tab));
  document.querySelectorAll("[data-panel]").forEach((panel) => panel.classList.toggle("hidden", panel.dataset.panel !== tab));
  if (tab === "logs") loadLogs();
  if (tab === "tasks") loadTasks();
}

function renderNodes() {
  const container = $("nodes");
  if (!state.nodes.length) {
    container.innerHTML = '<div class="card"><h3>No nodes</h3><p class="muted">Add a node from Nodes / Admin. The collector is outbound-only and needs no inbound SSH port.</p></div>';
    return;
  }
  container.innerHTML = state.nodes.map((node) => {
    const m = node.metrics || {};
    const status = node.status || "offline";
    return `<article class="card node-card">
      <div class="node-head">
        <div><h3>${esc(node.label)}</h3><div class="node-id">${esc(node.id)} · ${esc(node.role)}</div></div>
        <span class="pill ${esc(status)}">${esc(status)}</span>
      </div>
      <div class="bars">
        ${bar("CPU", m.cpu)}
        ${bar("Memory", m.memory_percent)}
        ${bar("Disk", m.disk_percent)}
      </div>
      <div class="node-meta">
        <span>uptime ${fmtUptime(m.uptime_s)}</span>
        <span>seen ${fmtAgo(node.age_s)}</span>
        <span>${(node.tags || []).join(", ") || "no tags"}</span>
      </div>
      <div class="node-actions">
        <button data-open="${esc(node.id)}">Open node</button>
        <button class="ghost" data-refresh-node="${esc(node.id)}">Refresh</button>
      </div>
    </article>`;
  }).join("");
  container.querySelectorAll("[data-open]").forEach((button) => button.addEventListener("click", () => openNode(button.dataset.open)));
  container.querySelectorAll("[data-refresh-node]").forEach((button) => button.addEventListener("click", async () => {
    try { await loadNode(false); } catch (error) { alert(error.message); }
  }));
}

function fmtUptime(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const s = Math.max(0, Math.floor(Number(seconds)));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}
function fmtAgo(age) {
  if (age === null || age === undefined) return "never";
  return age < 60 ? `${age}s ago` : `${Math.floor(age / 60)}m ago`;
}

async function openNode(id) {
  state.selected = id;
  showView("node");
  await loadNode(false);
}

async function loadNode(silent = false) {
  if (!state.selected) return;
  try {
    const node = await api(`/api/nodes/${encodeURIComponent(state.selected)}`);
    state.detail = node;
    $("node-title").textContent = node.label;
    $("node-status").textContent = node.status;
    $("node-status").className = `pill ${node.status}`;
    $("node-meta").textContent = `${node.host || "—"} · collector ${node.collector_version || "—"} · seen ${fmtAgo(node.age_s)}`;
    renderMetrics(node);
    renderServices(node.services || []);
    renderLogFiles(node.log_files || []);
    loadTasks();
    if (!silent) setActiveTab("metrics");
    if (state.tab === "logs") loadLogs();
  } catch (error) {
    if (!String(error.message).includes("authentication required")) {
      $("node-meta").textContent = error.message;
    }
  }
}

function renderMetrics(node) {
  const m = node.metrics || {};
  $("metrics-cards").innerHTML = `
    <div class="card metric-card"><div class="label">CPU</div><div class="big">${m.cpu === undefined || m.cpu === null ? "—" : m.cpu.toFixed(1) + "%"}</div><div>${bar("util", m.cpu)}</div></div>
    <div class="card metric-card"><div class="label">Memory</div><div class="big">${m.memory_percent === undefined || m.memory_percent === null ? "—" : m.memory_percent.toFixed(1) + "%"}</div><div>${bar("used", m.memory_percent)}</div></div>
    <div class="card metric-card"><div class="label">Disk</div><div class="big">${m.disk_percent === undefined || m.disk_percent === null ? "—" : m.disk_percent.toFixed(1) + "%"}</div><div>${bar("used", m.disk_percent)}</div></div>
    <div class="card metric-card"><div class="label">Uptime</div><div class="big">${esc(fmtUptime(m.uptime_s))}</div><div class="muted">${esc(m.hostname || "")} · ${esc(m.platform || "")}</div></div>`;
  const history = (node.metrics_history || []).slice().reverse();
  const rows = history.slice(-40);
  const max = Math.max(1, ...rows.map((r) => Math.max(Number(r.cpu) || 0, Number(r.memory_percent) || 0)));
  $("history-chart").innerHTML = rows.length ? rows.map((r) => {
    const h = Math.max(3, Math.round((Math.max(Number(r.cpu) || 0, Number(r.memory_percent) || 0) / max) * 100));
    return `<div class="col" style="height:${h}%" title="${esc(r.ts)} CPU=${r.cpu ?? "—"} MEM=${r.memory_percent ?? "—"}"></div>`;
  }).join("") : '<div class="muted" style="padding:12px">Waiting for the first collector heartbeat.</div>';
}

function renderServices(services) {
  if (!services.length) {
    $("services").innerHTML = '<div class="muted" style="padding:12px">No service snapshot yet, or the collector has not reported one.</div>';
    return;
  }
  $("services").innerHTML = `<table><thead><tr><th>Unit</th><th>State</th><th>Substate</th><th>Active</th><th>Description</th></tr></thead><tbody>
    ${services.map((s) => `<tr><td class="mono">${esc(s.name || s.unit || "—")}</td><td class="state ${stateClass(s.state)}">${esc(s.state || "—")}</td><td>${esc(s.sub_state || "—")}</td><td>${esc(s.active ?? "—")}</td><td>${esc(s.description || "")}</td></tr>`).join("")}
  </tbody></table>`;
}

function renderLogFiles(files) {
  const select = $("log-file");
  select.innerHTML = files.length ? files.map((file) => `<option value="${esc(file)}">${esc(file)}</option>`).join("") : '<option value="">No log files reported</option>';
  if (files.length && !files.includes(select.value)) select.value = files[0];
}

async function loadLogs() {
  if (!state.selected) return;
  const file = $("log-file").value;
  const lines = $("log-lines").value || "100";
  const q = $("log-q").value;
  if (!file) { $("logs").textContent = "No log files reported by this node."; return; }
  try {
    const data = await api(`/api/nodes/${encodeURIComponent(state.selected)}/logs?file=${encodeURIComponent(file)}&lines=${encodeURIComponent(lines)}&q=${encodeURIComponent(q)}`);
    const entries = data.logs || [];
    $("logs").textContent = entries.length ? entries.map((entry) => `### ${entry.file}\n${(entry.lines || []).join("\n")}`).join("\n\n") : "No matching log lines.";
  } catch (error) {
    $("logs").textContent = error.message;
  }
}

async function loadFiles(path = "/") {
  if (!state.selected) return;
  $("file-content").textContent = "Loading…";
  try {
    const data = await api(`/api/nodes/${encodeURIComponent(state.selected)}/files?path=${encodeURIComponent(path)}`);
    if (data.error) throw new Error(data.error);
    const entries = data.entries || data.result?.entries || data.result?.files || [];
    if (!entries.length) { $("files").innerHTML = '<div class="muted" style="padding:12px">No entries.</div>'; return; }
    $("files").innerHTML = `<table><thead><tr><th>Name</th><th>Type</th><th>Size</th><th>Modified</th><th></th></tr></thead><tbody>
      ${entries.map((entry) => `<tr data-path="${esc(entry.path || entry.name)}" data-type="${esc(entry.type || entry.kind || "")}">
        <td class="mono">${esc(entry.name || entry.path)}</td><td>${esc(entry.type || entry.kind || "—")}</td><td>${esc(formatSize(entry.size || entry.bytes))}</td><td>${esc(entry.mtime || entry.modified || "")}</td>
        <td>${entry.type === "file" || !entry.type ? `<button class="ghost small" data-read="${esc(entry.path || entry.name)}">Read</button>` : ""}</td>
      </tr>`).join("")}
    </tbody></table>`;
    $("files").querySelectorAll("[data-read]").forEach((button) => button.addEventListener("click", () => readFile(button.dataset.read)));
    $("files").querySelectorAll("tr[data-path]").forEach((row) => row.addEventListener("dblclick", () => {
      const entry = row.dataset;
      // Double-click a directory: refresh the listing.
      if (row.dataset.type === "directory") loadFiles(row.dataset.path);
    }));
  } catch (error) {
    $("files").innerHTML = `<div class="error" style="padding:12px">${esc(error.message)}</div>`;
    $("file-content").textContent = "";
  }
}

async function readFile(path) {
  if (!state.selected || !path) return;
  $("file-content").textContent = "Loading…";
  try {
    const data = await api(`/api/nodes/${encodeURIComponent(state.selected)}/file?path=${encodeURIComponent(path)}&limit=200000`);
    if (data.error) throw new Error(data.error);
    const content = data.content ?? data.result?.content ?? "";
    $("file-content").textContent = `### ${path}\n\n${content}`;
  } catch (error) {
    $("file-content").textContent = error.message;
  }
}

function formatSize(bytes) {
  if (bytes === null || bytes === undefined || isNaN(Number(bytes))) return "—";
  const n = Number(bytes);
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KiB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MiB`;
  return `${(n / 1024 ** 3).toFixed(1)} GiB`;
}

async function runTask(type, params = {}) {
  if (!state.selected) return;
  if (state.me?.role !== "admin") { alert("Admin role required for tasks."); return; }
  $("task-result").textContent = `Running ${type} on ${state.selected}…`;
  try {
    const data = await api("/api/tasks", { method: "POST", body: { node_id: state.selected, type, params, wait: true, timeout: 25 } });
    $("task-result").textContent = JSON.stringify(data, null, 2);
    loadTasks();
  } catch (error) {
    $("task-result").textContent = error.message;
  }
}

async function loadTasks() {
  if (!state.selected) return;
  try {
    const data = await api(`/api/tasks?node_id=${encodeURIComponent(state.selected)}`);
    const tasks = data.tasks || [];
    $("task-list").innerHTML = tasks.length ? `<table><thead><tr><th>ID</th><th>Type</th><th>Status</th><th>Created</th><th>Result / error</th></tr></thead><tbody>
      ${tasks.map((t) => `<tr><td>${esc(t.id)}</td><td>${esc(t.type)}</td><td class="state ${stateClass(t.status)}">${esc(t.status)}</td><td>${esc(t.created_at)}</td><td class="mono">${esc(truncate(t.error || (t.result ? JSON.stringify(t.result).slice(0, 600) : ""), 800))}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No tasks.</div>';
  } catch (error) {
    $("task-list").innerHTML = `<div class="error" style="padding:12px">${esc(error.message)}</div>`;
  }
}

function truncate(value, length) {
  const text = String(value ?? "");
  return text.length > length ? `${text.slice(0, length)}…` : text;
}

async function renderAgents() {
  try {
    const data = await api("/api/agents");
    const agents = data.agents || [];
    $("agents").innerHTML = agents.length ? `<table><thead><tr><th>Agent / job</th><th>Runtime</th><th>State</th><th>Current task</th><th>Source</th><th>Last heartbeat / run</th><th>Last run result</th></tr></thead><tbody>
      ${agents.map((agent) => `<tr><td class="mono">${esc(agent.agent_id || agent.display_name || agent.job_name)}</td><td>${esc(agent.runtime || "—")}</td><td class="state ${stateClass(agent.state)}">${esc(agent.state || "—")}</td><td>${esc(agent.current_task || agent.message || "—")}</td><td>${esc(agent.source || "—")}</td><td>${esc(agent.last_heartbeat_at || agent.last_run?.finished_at || "—")}</td><td class="mono">${esc(agent.last_run ? `${agent.last_run.status || ""} ${agent.last_run.exit_code ?? ""} ${truncate(agent.last_run.output_excerpt || "", 200)}` : "—")}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No agent runtime records yet.</div>';
    $("hermes-jobs").innerHTML = (data.hermes_jobs || []).length ? `<table><thead><tr><th>Job</th><th>Schedule</th><th>Enabled</th><th>Last status</th><th>Error</th><th>Next run</th></tr></thead><tbody>
      ${(data.hermes_jobs || []).map((job) => `<tr><td class="mono">${esc(job.name || job.id)}</td><td>${esc(job.schedule)}</td><td>${job.paused ? "paused" : job.enabled ? "enabled" : "disabled"}</td><td class="state ${stateClass(job.last_status)}">${esc(job.last_status || "—")}</td><td class="mono">${esc(truncate(job.last_error, 300))}</td><td>${esc(job.next_run || "—")}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No Hermes cron jobs could be read.</div>';
    const counts = data.support_counts || {};
    $("support-counts").innerHTML = `<div class="node-meta">
      <span>total ${esc(counts.total ?? "—")}</span><span>pending_review ${esc(counts.pending_review ?? "—")}</span>
      <span>missing Discord ${esc(counts.missing_discord ?? "—")}</span><span>stale &gt;60m ${esc(counts.stale_pending_review ?? "—")}</span>
      <span class="mono">${esc(data.blotter_db)}</span>
    </div>`;
  } catch (error) {
    $("agents").innerHTML = `<div class="error" style="padding:12px">${esc(error.message)}</div>`;
  }
}

async function renderAlerts() {
  try {
    const [alerts, audit] = await Promise.all([api("/api/alerts"), api("/api/audit")]);
    $("alerts").innerHTML = (alerts.alerts || []).length ? `<table><thead><tr><th>Time</th><th>Level</th><th>Title</th><th>Body</th></tr></thead><tbody>
      ${(alerts.alerts || []).map((a) => `<tr><td>${esc(a.ts)}</td><td class="state ${stateClass(a.level)}">${esc(a.level)}</td><td>${esc(a.title)}</td><td class="mono">${esc(truncate(a.body || "", 1000))}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No alerts yet.</div>';
    $("audit").innerHTML = (audit.events || []).length ? `<table><thead><tr><th>Time</th><th>Actor</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead><tbody>
      ${(audit.events || []).map((e) => `<tr><td>${esc(e.ts)}</td><td>${esc(e.actor)}</td><td>${esc(e.action)}</td><td>${esc(e.target || "—")}</td><td class="mono">${esc(truncate(e.detail || "", 500))}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No audit entries.</div>';
  } catch (error) {
    $("alerts").innerHTML = `<div class="error" style="padding:12px">${esc(error.message)}</div>`;
  }
}

async function renderAdmin() {
  try {
    const [nodes, users] = await Promise.all([api("/api/nodes"), api("/api/users")]);
    $("admin-nodes").innerHTML = nodes.nodes.length ? `<table><thead><tr><th>ID</th><th>Label</th><th>Role</th><th>Tags</th><th>Status</th><th>Last seen</th><th>Collector</th></tr></thead><tbody>
      ${nodes.nodes.map((node) => `<tr><td class="mono">${esc(node.id)}</td><td>${esc(node.label)}</td><td>${esc(node.role)}</td><td>${esc((node.tags || []).join(", "))}</td><td class="state ${stateClass(node.status)}">${esc(node.status)}</td><td>${esc(node.last_seen_at || "never")}</td><td>${esc(node.collector_version || "—")}</td></tr>`).join("")}
    </tbody></table>` : '<div class="muted" style="padding:12px">No nodes yet.</div>';
    $("users").innerHTML = `<table><thead><tr><th>Username</th><th>Role</th><th>Active</th><th>Created</th></tr></thead><tbody>
      ${users.users.map((user) => `<tr><td class="mono">${esc(user.username)}</td><td>${esc(user.role)}</td><td>${user.is_active ? "yes" : "no"}</td><td>${esc(user.created_at)}</td></tr>`).join("")}
    </tbody></table>`;
    $("killtoggle").textContent = "Toggle maintenance";
    const k = await api("/api/killswitch");
    $("maintenance").classList.toggle("hidden", !k.maintenance);
  } catch (error) {
    $("admin-nodes").innerHTML = `<div class="error" style="padding:12px">${esc(error.message)}</div>`;
  }
}

$("login-form").addEventListener("submit", loginSubmit);
$("logout").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST", body: {} }); } catch (error) { /* ignore */ }
  showLogin();
});
$("refresh-top").addEventListener("click", loadAll);
$("node-back").addEventListener("click", () => { state.selected = null; state.detail = null; showView("overview"); });
document.querySelectorAll("#nav button").forEach((button) => button.addEventListener("click", () => showView(button.dataset.nav)));
document.querySelectorAll("#node-tabs button").forEach((button) => button.addEventListener("click", () => setActiveTab(button.dataset.tab)));

$("refresh-node").addEventListener?.("click", () => loadNode(false));
$("svc-status").addEventListener("click", async () => {
  const unit = $("svc-unit").value.trim();
  if (!unit) return alert("Enter a unit name.");
  await runTask("service_status", { unit });
});
$("svc-do").addEventListener("click", async () => {
  const unit = $("svc-unit").value.trim();
  const action = $("svc-action").value;
  if (!unit || !action) return alert("Enter a unit and choose an action.");
  if (!confirm(`Run ${action} on ${unit}?`)) return;
  await runTask("service_action", { unit, action });
});
$("svc-unit").addEventListener("keydown", (event) => { if (event.key === "Enter") $("svc-status").click(); });
$("log-refresh").addEventListener("click", loadLogs);
$("log-file").addEventListener("change", loadLogs);
$("log-q").addEventListener("input", () => { if (state.logsTimer) clearInterval(state.logsTimer); if ($("log-follow").checked) state.logsTimer = setInterval(loadLogs, 5000); else loadLogs(); });
$("log-follow").addEventListener("change", () => { if (state.logsTimer) clearInterval(state.logsTimer); if ($("log-follow").checked) state.logsTimer = setInterval(loadLogs, 5000); });
$("file-list").addEventListener("click", () => loadFiles($("file-path").value || "/"));
$("file-read").addEventListener("click", () => readFile($("file-path").value));
$("task-run").addEventListener("click", () => {
  const type = state.taskKind;
  if (!type) return alert("Choose a task first.");
  if (type === "service_status") return runTask(type, { unit: $("task-unit").value.trim() });
  if (type === "service_action") {
    const action = prompt("Action (start/stop/restart):");
    if (!action) return;
    return runTask(type, { unit: $("task-unit").value.trim(), action });
  }
  if (type === "log_tail") return runTask(type, { file: $("task-path").value.trim(), lines: Number($("task-lines").value || 100) });
  if (type === "file_list") return runTask(type, { path: $("task-path").value.trim() || "/" });
  if (type === "file_read") return runTask(type, { path: $("task-path").value.trim(), limit: 200000 });
  if (type === "content_dryrun") return runTask(type, { hours: 24 });
  return runTask(type, {});
});
document.querySelectorAll("[data-task]").forEach((button) => button.addEventListener("click", () => {
  state.taskKind = button.dataset.task;
  $("task-run").textContent = `Run ${button.dataset.task}`;
  if (button.dataset.task === "service_status" || button.dataset.task === "service_action") $("task-path").placeholder = "unit name";
  if (button.dataset.task === "log_tail" || button.dataset.task === "file_list" || button.dataset.task === "file_read") $("task-path").placeholder = "/path/on/node";
}));
$("add-node").addEventListener("click", async () => {
  $("onboarding").textContent = "Creating…";
  try {
    const data = await api("/api/nodes", { method: "POST", body: {
      id: $("new-node-id").value.trim(),
      label: $("new-node-label").value.trim() || $("new-node-id").value.trim(),
      role: $("new-node-role").value,
      tags: $("new-node-tags").value,
    }});
    $("onboarding").textContent = `${data.install_command}\n\nToken (shown once): ${data.token}\n\nNode: ${data.node}`;
  } catch (error) {
    $("onboarding").textContent = error.message;
  }
});
$("add-user").addEventListener("click", async () => {
  try {
    await api("/api/users", { method: "POST", body: { username: $("new-user").value.trim(), role: $("new-user-role").value, password: $("new-user-pass").value } });
    $("new-user-pass").value = "";
    renderAdmin();
  } catch (error) { alert(error.message); }
});
$("killtoggle").addEventListener("click", async () => {
  try {
    const current = await api("/api/killswitch");
    await api("/api/killswitch", { method: "POST", body: { on: !current.maintenance } });
    await renderAdmin();
  } catch (error) { alert(error.message); }
});
$("modal-close").addEventListener("click", () => $("modal").classList.add("hidden"));
$("modal").addEventListener("click", (event) => { if (event.target.id === "modal") $("modal").classList.add("hidden"); });

setInterval(() => { if (!state.me) return; loadAll(); }, 5000);
(async function boot() {
  try {
    const me = await api("/api/me");
    showApp(me);
  } catch (error) {
    showLogin();
  }
})();
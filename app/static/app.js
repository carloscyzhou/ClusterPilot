/* ClusterPilot Frontend Controller (WebSocket Live Push + Web SSH + Reverse Proxy Prefix) */
const BASE_PATH = (() => {
  const p = window.location.pathname.replace(/\/+$/, "");
  if (!p || p === "/") return "";
  return p;
})();

function appUrl(path) {
  return `${BASE_PATH}${path}`;
}

const state = {
  token: localStorage.getItem("cp_token") || "",
  user: null,
  summary: null,
  servers: [],
  tasks: [],
  globalOccupancy: null,
  mcpInfo: null,
  mcpKeys: [],
  lastCreatedMcpKey: "",
  llmProviders: [],
  llmKeys: [],
  llmRelayInfo: null,
  llmProviderFilter: "all",
  llmModalModels: [],
  llmModalSelectedModel: "",
  llmUsageKeyId: null,
  llmUsageTab: "env",
  llmUsageModels: [],
  llmUsageSelectedModel: "",
  auditLogs: [],
  auditOffset: 0,
  auditHasMore: true,
  auditLoading: false,
  users: [],
  taskFilter: "",
  taskServerFilter: "",
  activeView: "dashboard",
  ws: null,
  wsReconnectTimer: null,
  wsConnectTimeout: null,
  wsPingTimer: null,
  wsLastMsgAt: 0,
  httpFallbackTimer: null,
  bootstrapLogTimer: null,
  detailServerId: null,
  detailData: null,
  sshSessions: [],
  activeSshTabId: null,
  sshSeq: 1,
};

function fmtDateTimeShort(ts) {
  if (!ts) return "无期限";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/* ---------------- Instant Hover Tooltip ---------------- */
(function initHoverTooltip() {
  const tip = document.getElementById("hoverTooltip");
  if (!tip) return;
  let activeEl = null;

  function positionTip(e) {
    const pad = 12;
    let x = e.clientX + 14;
    let y = e.clientY + 16;
    const rect = tip.getBoundingClientRect();
    if (x + rect.width + pad > window.innerWidth) x = Math.max(pad, e.clientX - rect.width - 14);
    if (y + rect.height + pad > window.innerHeight) y = Math.max(pad, e.clientY - rect.height - 14);
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  }

  document.addEventListener("mouseover", (e) => {
    let target = e.target.closest("[data-tip-html], [data-tip], .truncate, .truncate-cmd");
    let htmlTip = "";
    let text = "";
    if (target) {
      htmlTip = target.getAttribute("data-tip-html") || "";
      text = target.getAttribute("data-tip") || "";
      if (!htmlTip && !text && (target.classList.contains("truncate") || target.classList.contains("truncate-cmd"))) {
        if (target.scrollWidth > target.clientWidth + 1) {
          text = target.getAttribute("data-full") || target.textContent.trim();
        }
      }
    }
    if (!htmlTip && !text) {
      const td = e.target.closest("td");
      if (td && !td.querySelector("button") && td.scrollWidth > td.clientWidth + 1) {
        target = td;
        text = td.getAttribute("data-full") || td.textContent.replace(/\s+/g, " ").trim();
      }
    }
    if ((!htmlTip && !text) || !target) return;
    activeEl = target;
    if (htmlTip) {
      tip.innerHTML = htmlTip;
    } else {
      tip.textContent = text;
    }
    tip.style.display = "block";
    positionTip(e);
  });

  document.addEventListener("mousemove", (e) => {
    if (activeEl && tip.style.display === "block") positionTip(e);
  });

  document.addEventListener("mouseout", (e) => {
    if (activeEl && !activeEl.contains(e.relatedTarget)) {
      activeEl = null;
      tip.style.display = "none";
    }
  });

  // Global click-to-copy for any visually truncated table cell / text with ellipsis
  document.addEventListener("click", (e) => {
    if (e.target.closest("button, a, input, select, textarea, .task-name-link, .badge-clickable")) return;
    const sel = window.getSelection && window.getSelection().toString();
    if (sel && sel.length > 0) return;

    let target = e.target.closest(".truncate, .truncate-cmd");
    if (!target || target.scrollWidth <= target.clientWidth + 1) {
      const td = e.target.closest("td");
      if (td && !td.querySelector("button") && td.scrollWidth > td.clientWidth + 1) {
        target = td;
      } else {
        return;
      }
    }
    const fullText = (target.getAttribute("data-full") || target.textContent || "").replace(/\s+/g, " ").trim();
    if (!fullText) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(fullText).then(
        () => toast("已复制完整内容", "success"),
        () => {
          const ta = document.createElement("textarea");
          ta.value = fullText;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          document.body.removeChild(ta);
          toast("已复制完整内容", "success");
        }
      );
    } else {
      const ta = document.createElement("textarea");
      ta.value = fullText;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      toast("已复制完整内容", "success");
    }
  });
})();

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(msg, type = "info") {
  const box = document.getElementById("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString();
}

function fmtDuration(sec) {
  if (sec === null || sec === undefined) return "无期限";
  if (sec <= 0) return "已到期";
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (d > 0) return `${d}天 ${h}时`;
  if (h > 0) return `${h}时 ${m}分`;
  return `${Math.max(1, m)}分`;
}

function toLocalDatetimeInput(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function releaseBadgeHtml(srv) {
  if (!srv.release_at) return `<span class="mono" style="color:var(--text-muted);font-size:12.5px;">无期限</span>`;
  if (srv.is_expired) return `<span class="mono" style="color:#f87171;font-weight:600;font-size:12.5px;" data-tip="已于 ${esc(fmtTime(srv.release_at))} 到期">已到期</span>`;
  const rem = srv.remaining_seconds || 0;
  const urgent = srv.is_expiring_soon || rem <= 86400;
  const style = urgent ? "color:#f87171;font-weight:600;font-size:12.5px;" : "color:#cbd5e1;font-size:12.5px;";
  return `<span class="mono" style="${style}" data-tip="释放时间: ${esc(fmtTime(srv.release_at))}">剩 ${esc(fmtDuration(rem))}</span>`;
}

function updateServerExpirySortHeader() {
  const ind = document.getElementById("thServerExpiryInd");
  if (!ind) return;
  const m = state.serverSortMode || "custom";
  ind.textContent = m === "expiry_asc" ? "↑" : m === "expiry_desc" ? "↓" : "";
}

function sortServersForUser(list) {
  const arr = [...(list || [])];
  const m = state.serverSortMode || "custom";
  if (m === "expiry_asc") {
    arr.sort((a, b) => {
      const ra = a.release_at ? Number(a.release_at) : Infinity;
      const rb = b.release_at ? Number(b.release_at) : Infinity;
      return ra !== rb ? ra - rb : (a.sort_order || 0) - (b.sort_order || 0);
    });
  } else if (m === "expiry_desc") {
    arr.sort((a, b) => {
      const ra = a.release_at ? Number(a.release_at) : -Infinity;
      const rb = b.release_at ? Number(b.release_at) : -Infinity;
      return ra !== rb ? rb - ra : (a.sort_order || 0) - (b.sort_order || 0);
    });
  }
  return arr;
}

async function cycleServerExpirySort() {
  const cur = state.serverSortMode || "custom";
  const next = cur === "custom" ? "expiry_asc" : cur === "expiry_asc" ? "expiry_desc" : "custom";
  state.serverSortMode = next;
  updateServerExpirySortHeader();
  renderServersTable();
  renderDashboard();
  const label = next === "expiry_asc" ? "按到期时间升序（最快到期优先）" : next === "expiry_desc" ? "按到期时间降序" : "已恢复默认拖动顺序";
  toast(label);
  try {
    await api("/api/auth/preferences", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server_sort_mode: next }),
    });
  } catch {}
}

let _pendingMutations = 0;

function setGlobalLoading(delta, text = "处理中...") {
  _pendingMutations = Math.max(0, _pendingMutations + delta);
  const bar = document.getElementById("globalLoadingBar");
  const pill = document.getElementById("globalLoadingPill");
  const txt = document.getElementById("globalLoadingText");
  if (!bar || !pill) return;
  if (_pendingMutations > 0) {
    if (txt) txt.textContent = text;
    bar.classList.add("active");
    pill.classList.add("active");
  } else {
    bar.classList.remove("active");
    pill.classList.remove("active");
  }
}

async function withFormSubmit(formEl, fn) {
  let btn = formEl ? formEl.querySelector('button[type="submit"]') : null;
  if (!btn && formEl && formEl.id) {
    btn = document.querySelector(`button[type="submit"][form="${formEl.id}"]`);
  }
  if (btn && btn.disabled) return;
  const origHtml = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span> 提交中...`;
  }
  try {
    await fn();
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origHtml;
    }
  }
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const isMutation = method !== "GET" && method !== "HEAD";
  const headers = Object.assign({}, opts.headers || {});
  if (state.token) {
    headers["Authorization"] = `Bearer ${state.token}`;
  }
  const url = path.startsWith("http") ? path : appUrl(path);
  if (isMutation) setGlobalLoading(1, opts.loadingText || "正在提交...");
  try {
    const res = await fetch(url, Object.assign({}, opts, { headers }));
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (res.status === 401 && !path.startsWith("/api/auth/login")) {
      disconnectWebSocket();
      showAuthOverlay();
      throw new Error((data && data.detail) || "请先登录");
    }
    if (!res.ok) {
      const detail = (data && (data.detail || data.message)) || `HTTP ${res.status}`;
      throw new Error(detail);
    }
    return data;
  } finally {
    if (isMutation) setGlobalLoading(-1);
  }
}

function statusLabel(st) {
  const map = {
    online: "在线",
    offline: "离线",
    unknown: "未探测",
    pending: "待启动",
    queued: "排队中",
    uploading: "上传中",
    running: "运行中",
    paused: "已暂停",
    completed: "已完成",
    failed: "失败",
    stopped: "已停止",
    deploying: "部署中",
    monitoring: "监测中",
    error: "异常",
  };
  return map[st] || st;
}

function badgeHtml(st, extraClass = "") {
  return `<span class="badge badge-${esc(st)} ${extraClass}"><span class="dot"></span>${esc(statusLabel(st))}</span>`;
}

function meterColor(pct) {
  if (pct >= 85) return "high";
  if (pct >= 65) return "warn";
  return "";
}

function openModal(id) {
  document.getElementById(id).classList.add("open");
}

function stopLogPollTimer() {
  if (state.logPollTimer) {
    clearInterval(state.logPollTimer);
    state.logPollTimer = null;
  }
}

let _confirmResolver = null;
function confirmAction({ title = "确认操作", message = "确定执行此操作吗？", confirmText = "确认", danger = true } = {}) {
  return new Promise((resolve) => {
    _confirmResolver = resolve;
    document.getElementById("confirmModalTitle").textContent = title;
    document.getElementById("confirmModalMessage").textContent = message;
    const okBtn = document.getElementById("confirmModalOkBtn");
    okBtn.textContent = confirmText;
    okBtn.className = `btn btn-sm ${danger ? "btn-danger" : "btn-warning"}`;
    openModal("confirmModal");
  });
}

function resolveConfirmModal(ok) {
  closeModal("confirmModal");
  if (_confirmResolver) {
    const fn = _confirmResolver;
    _confirmResolver = null;
    fn(!!ok);
  }
}

function closeModal(id) {
  document.getElementById(id).classList.remove("open");
  if (id === "logModal") {
    stopLogPollTimer();
    if (state.bootstrapLogTimer) {
      clearInterval(state.bootstrapLogTimer);
      state.bootstrapLogTimer = null;
    }
    state.logLivePaused = false;
    state.logLivePullFn = null;
    setLogLiveIndicator(false, false);
  }
}

/* ---------------- WebSocket Live Connection (with HTTP Fallback) ---------------- */
function setWsStatus(mode, text) {
  const dot = document.getElementById("wsDot");
  const label = document.getElementById("wsText");
  if (dot) dot.className = `ws-dot ${mode}`;
  if (label) label.textContent = text;
  const mDot = document.getElementById("mobileWsDot");
  if (mDot) {
    mDot.className = `ws-dot ${mode}`;
    mDot.title = text;
  }
  const ov = document.getElementById("disconnectOverlay");
  if (ov) {
    if (!state.user || mode === "connected") {
      ov.classList.remove("open");
    } else if (mode === "disconnected") {
      ov.classList.add("open");
    }
  }
}

function syncOccupancyBadgesInPlace() {
  for (const s of state.servers) {
    const badgeEl = document.getElementById(`occ_badge_${s.id}`);
    if (badgeEl) {
      badgeEl.innerHTML =
        s.status !== "online"
          ? badgeHtml("offline")
          : (s.active_tasks || 0) > 0
          ? `<span class="badge badge-running">任务中</span>`
          : s.occupancy_status === "running"
          ? `<span class="badge badge-purple">占用守护</span>`
          : badgeHtml(s.occupancy_status || "stopped");
    }
    const metaEl = document.getElementById(`occ_meta_${s.id}`);
    if (metaEl) {
      metaEl.textContent = `PID: ${s.occupancy_pid || "-"} · 版本: ${s.occupancy_deployed_hash || "自动部署"}`;
    }
  }
}

function applyClusterSnapshot(summary, servers, tasks, resourceGroups = null) {
  state.summary = summary;
  state.servers = servers || [];
  state.tasks = tasks || [];
  if (Array.isArray(resourceGroups)) {
    state.resourceGroups = resourceGroups;
    syncDashboardScopeOptions();
    if (state.activeView === "groups") {
      renderResourceGroupsGrid();
    }
  }
  renderDashboard();
  renderServersTable();
  renderTasks();
  if (state.activeView === "occupancy") {
    syncOccupancyBadgesInPlace();
  }
  if (state.detailServerId !== null && state.detailData) {
    const freshSrv = state.servers.find((x) => x.id === state.detailServerId);
    if (freshSrv) {
      state.detailData.server = freshSrv;
      renderServerDetail();
    }
  }
  if (state.activeView === "audit") loadAuditLogs(true);
}

async function fetchStateViaHttp() {
  if (!state.token || !state.user) return;
  try {
    const [summary, servers, tasks, rgRes] = await Promise.all([
      api("/api/summary"),
      api("/api/servers"),
      api("/api/tasks"),
      api("/api/resource-groups").catch(() => ({ groups: state.resourceGroups || [] })),
    ]);
    applyClusterSnapshot(summary, servers, tasks, rgRes.groups || []);
    if (state.detailServerId !== null) {
      const detail = await api(`/api/servers/${state.detailServerId}/detail`);
      if (state.detailServerId !== null) {
        state.detailData = detail;
        renderServerDetail();
      }
    }
    state.wsLastMsgAt = Date.now();
  } catch {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      setWsStatus("disconnected", "连接已断开，重连中...");
    }
  }
}

function startHttpFallback() {
  if (state.httpFallbackTimer) return;
  fetchStateViaHttp();
  state.httpFallbackTimer = setInterval(fetchStateViaHttp, 4000);
}

function stopHttpFallback() {
  if (state.httpFallbackTimer) {
    clearInterval(state.httpFallbackTimer);
    state.httpFallbackTimer = null;
  }
}

function disconnectSseStream() {
  if (state.sse) {
    try {
      state.sse.onopen = null;
      state.sse.onmessage = null;
      state.sse.onerror = null;
      state.sse.close();
    } catch {}
    state.sse = null;
  }
  if (state.sseReconnectTimer) {
    clearTimeout(state.sseReconnectTimer);
    state.sseReconnectTimer = null;
  }
}

function connectSseStream() {
  disconnectSseStream();
  if (!state.token || !state.user) return;
  if (typeof EventSource === "undefined") {
    setWsStatus("disconnected", "连接断开");
    startHttpFallback();
    return;
  }
  const sseUrl = `${appUrl("/api/events/stream")}?token=${encodeURIComponent(state.token)}`;
  const es = new EventSource(sseUrl);
  state.sse = es;

  es.onopen = () => {
    stopHttpFallback();
    setWsStatus("connected", "实时长连接");
  };

  es.onmessage = (ev) => {
    state.wsLastMsgAt = Date.now();
    stopHttpFallback();
    setWsStatus("connected", "实时长连接");
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "state") {
        applyClusterSnapshot(msg.summary, msg.servers, msg.tasks, msg.resource_groups);
      }
    } catch {}
  };

  es.onerror = () => {
    disconnectSseStream();
    setWsStatus("disconnected", "连接断开");
    startHttpFallback();
    state.sseReconnectTimer = setTimeout(() => {
      if (state.token && state.user) connectSseStream();
    }, 5000);
  };
}

function disconnectWebSocket(stopFallback = true) {
  if (state.wsReconnectTimer) clearTimeout(state.wsReconnectTimer);
  if (state.wsConnectTimeout) clearTimeout(state.wsConnectTimeout);
  if (state.wsPingTimer) clearInterval(state.wsPingTimer);
  if (stopFallback) {
    stopHttpFallback();
    disconnectSseStream();
  }
  state.wsReconnectTimer = null;
  state.wsConnectTimeout = null;
  state.wsPingTimer = null;
  if (state.ws) {
    try {
      state.ws.onopen = null;
      state.ws.onmessage = null;
      state.ws.onclose = null;
      state.ws.onerror = null;
      state.ws.close();
    } catch {}
    state.ws = null;
  }
  if (stopFallback) setWsStatus("disconnected", "未连接");
}

function connectWebSocket() {
  disconnectWebSocket(false);
  disconnectSseStream();
  if (!state.token) return;

  // Always pull fresh data immediately
  fetchStateViaHttp();

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}${appUrl("/ws/live")}?token=${encodeURIComponent(state.token)}`;
  setWsStatus("reconnecting", "连接中...");

  const ws = new WebSocket(url);
  state.ws = ws;
  let wsConnected = false;

  const fallbackToSse = () => {
    if (wsConnected) return;
    if (state.wsConnectTimeout) clearTimeout(state.wsConnectTimeout);
    if (state.ws === ws) {
      try {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onclose = null;
        ws.onerror = null;
        ws.close();
      } catch {}
      state.ws = null;
    }
    // Upgrade to native HTTP/HTTPS SSE persistent push stream (works through IIS ARR!)
    connectSseStream();
  };

  state.wsConnectTimeout = setTimeout(fallbackToSse, 2000);

  ws.onopen = () => {
    wsConnected = true;
    if (state.wsConnectTimeout) clearTimeout(state.wsConnectTimeout);
    state.wsLastMsgAt = Date.now();
    stopHttpFallback();
    disconnectSseStream();
    setWsStatus("connected", "实时长连接");
    if (state.detailServerId !== null) {
      ws.send(JSON.stringify({ type: "subscribe_server", server_id: state.detailServerId }));
    }
    state.wsPingTimer = setInterval(() => {
      const staleMs = Date.now() - (state.wsLastMsgAt || 0);
      if (ws.readyState !== WebSocket.OPEN || staleMs > 15000) {
        // Zombie / half-open WebSocket detected: force-close, show disconnect overlay, and reconnect
        clearInterval(state.wsPingTimer);
        state.wsPingTimer = null;
        try { ws.close(); } catch {}
        setWsStatus("disconnected", "连接已断开，重连中...");
        scheduleWsReconnect();
        return;
      }
      try {
        ws.send(JSON.stringify({ type: "ping" }));
      } catch {
        setWsStatus("disconnected", "连接已断开，重连中...");
        scheduleWsReconnect();
      }
    }, 5000);
  };

  ws.onmessage = (ev) => {
    state.wsLastMsgAt = Date.now();
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "state") {
        applyClusterSnapshot(msg.summary, msg.servers, msg.tasks, msg.resource_groups);
      } else if (msg.type === "server_detail" && msg.server_id === state.detailServerId) {
        state.detailData = msg;
        renderServerDetail();
      }
    } catch {}
  };

  ws.onclose = (ev) => {
    if (state.wsConnectTimeout) clearTimeout(state.wsConnectTimeout);
    if (state.wsPingTimer) clearInterval(state.wsPingTimer);
    if (ev.code === 4401) {
      stopHttpFallback();
      disconnectSseStream();
      showAuthOverlay();
      return;
    }
    if (!wsConnected) {
      fallbackToSse();
      return;
    }
    setWsStatus("disconnected", "连接断开");
    startHttpFallback();
    state.wsReconnectTimer = setTimeout(() => {
      if (state.token && state.user) connectWebSocket();
    }, 5000);
  };

  ws.onerror = () => {
    if (!wsConnected) {
      fallbackToSse();
    } else {
      try { ws.close(); } catch {}
    }
  };
}

function isLiveConnected() {
  const wsOk = !!(state.ws && state.ws.readyState === WebSocket.OPEN);
  const sseOk = !!(state.sse && state.sse.readyState === EventSource.OPEN);
  return wsOk || sseOk;
}

function isLiveConnecting() {
  const wsConn = !!(state.ws && state.ws.readyState === WebSocket.CONNECTING);
  const sseConn = !!(state.sse && state.sse.readyState === EventSource.CONNECTING);
  return wsConn || sseConn;
}

// Persistent auto-reconnect & staleness watchdog:
// 1. If disconnected -> retry live connection every 5s.
// 2. If connected (WS or SSE) but > 12s without receiving a server push (e.g. proxy buffered stream) ->
//    pull fresh snapshot via HTTP immediately so offline transitions NEVER wait for page switch!
setInterval(() => {
  if (!state.token || !state.user) return;
  if (!isLiveConnected() && !isLiveConnecting()) {
    connectWebSocket();
  } else if (isLiveConnected() && state.wsLastMsgAt && Date.now() - state.wsLastMsgAt > 12000) {
    fetchStateViaHttp();
  }
}, 5000);

// Immediately reconnect when browser/phone regains network or wakes from background
window.addEventListener("online", () => {
  if (state.token && state.user && !isLiveConnected()) {
    connectWebSocket();
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.token && state.user && !isLiveConnected()) {
    connectWebSocket();
  }
});

function sendWs(payload) {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify(payload));
  }
}

/* ---------------- Multi-Tab Persistent Web SSH Terminal (with VT100 Screen Emulator) ---------------- */
function createVtScreen(maxLines = 2500) {
  let lines = [""];
  let row = 0;
  let col = 0;
  let mode = "normal"; // "normal" | "esc" | "csi" | "osc" | "osc_esc"
  let paramBuf = "";

  function ensureRow(r) {
    while (lines.length <= r) lines.push("");
    if (lines.length > maxLines) {
      const drop = lines.length - maxLines;
      lines.splice(0, drop);
      row = Math.max(0, row - drop);
    }
  }

  function putChar(ch) {
    ensureRow(row);
    let ln = lines[row];
    if (col > ln.length) {
      ln = ln + " ".repeat(col - ln.length);
    }
    lines[row] = ln.slice(0, col) + ch + ln.slice(col + 1);
    col += 1;
  }

  function handleCsi(paramsRaw, finalCh) {
    const clean = paramsRaw.replace(/^[?>=!]+/, "");
    const parts = clean ? clean.split(";").map((x) => parseInt(x, 10) || 0) : [];
    const n1 = parts[0] || 1;

    switch (finalCh) {
      case "K": {
        // Erase in Line (0 = cursor to EOL, 1 = BOL to cursor, 2 = entire line)
        ensureRow(row);
        const m = parts[0] || 0;
        const ln = lines[row];
        if (m === 0) {
          lines[row] = ln.slice(0, col);
        } else if (m === 1) {
          lines[row] = " ".repeat(Math.min(col + 1, ln.length)) + ln.slice(col + 1);
        } else if (m === 2) {
          lines[row] = "";
        }
        break;
      }
      case "J": {
        // Erase in Display
        const m = parts[0] || 0;
        if (m === 2 || m === 3) {
          lines = [""];
          row = 0;
          col = 0;
        } else if (m === 0) {
          ensureRow(row);
          lines[row] = lines[row].slice(0, col);
          lines = lines.slice(0, row + 1);
        }
        break;
      }
      case "D": // Cursor Backward
        col = Math.max(0, col - n1);
        break;
      case "C": // Cursor Forward
        ensureRow(row);
        col = col + n1;
        if (col > lines[row].length) {
          lines[row] = lines[row] + " ".repeat(col - lines[row].length);
        }
        break;
      case "A": // Cursor Up
        row = Math.max(0, row - n1);
        break;
      case "B": // Cursor Down
        row = row + n1;
        ensureRow(row);
        break;
      case "G": // Cursor Horizontal Absolute (1-based)
        col = Math.max(0, n1 - 1);
        break;
      case "H":
      case "f": {
        // Cursor Position (used on clear screen \x1b[H\x1b[2J)
        if (!clean) {
          col = 0;
        } else {
          const targetCol = (parts[1] || 1) - 1;
          col = Math.max(0, targetCol);
        }
        break;
      }
      case "P": {
        // Delete N Characters at cursor (DCH)
        ensureRow(row);
        const ln = lines[row];
        lines[row] = ln.slice(0, col) + ln.slice(col + n1);
        break;
      }
      case "@": {
        // Insert N Blank Characters at cursor (ICH)
        ensureRow(row);
        const ln = lines[row];
        lines[row] = ln.slice(0, col) + " ".repeat(n1) + ln.slice(col);
        break;
      }
      default:
        break;
    }
  }

  function feed(chunk) {
    for (let i = 0; i < chunk.length; i++) {
      const ch = chunk[i];
      const code = ch.charCodeAt(0);

      if (mode === "normal") {
        if (ch === "\x1b") {
          mode = "esc";
        } else if (ch === "\r") {
          col = 0;
        } else if (ch === "\n") {
          row += 1;
          ensureRow(row);
        } else if (ch === "\b" || code === 8) {
          col = Math.max(0, col - 1);
        } else if (ch === "\t") {
          const spaces = 8 - (col % 8);
          for (let s = 0; s < spaces; s++) putChar(" ");
        } else if (code === 7) {
          // BEL ignore
        } else if (code >= 32) {
          putChar(ch);
        }
      } else if (mode === "esc") {
        if (ch === "[") {
          mode = "csi";
          paramBuf = "";
        } else if (ch === "]") {
          mode = "osc";
        } else if (ch === "c") {
          // Full reset
          lines = [""];
          row = 0;
          col = 0;
          mode = "normal";
        } else if (ch === "(" || ch === ")") {
          // Charset designation consumes 1 more char; skip next safely
          i += 1;
          mode = "normal";
        } else {
          mode = "normal";
        }
      } else if (mode === "csi") {
        if (code >= 0x40 && code <= 0x7e) {
          handleCsi(paramBuf, ch);
          mode = "normal";
        } else {
          paramBuf += ch;
        }
      } else if (mode === "osc") {
        if (code === 7) {
          mode = "normal";
        } else if (ch === "\x1b") {
          mode = "osc_esc";
        }
      } else if (mode === "osc_esc") {
        mode = ch === "\\" ? "normal" : "osc";
      }
    }
  }

  function clear() {
    lines = [""];
    row = 0;
    col = 0;
  }

  function render() {
    return lines.join("\n");
  }

  return { feed, clear, render };
}

function getActiveSshSession() {
  return state.sshSessions.find((s) => s.id === state.activeSshTabId) || null;
}

function updateActiveSshIndicator() {
  const btn = document.getElementById("activeSshBtn");
  const mBtn = document.getElementById("mobileSshBtn");
  const count = state.sshSessions.length;
  if (btn) {
    btn.style.display = count > 0 ? "flex" : "none";
    if (count > 0) btn.textContent = `活跃终端 (${count})`;
  }
  if (mBtn) {
    mBtn.style.display = count > 0 ? "inline-flex" : "none";
    if (count > 0) mBtn.textContent = `终端 (${count})`;
  }
}

function closeSshPickerMenu() {
  const menu = document.getElementById("sshPickerMenu");
  if (menu) menu.classList.remove("open");
}

document.addEventListener("click", (e) => {
  if (!e.target.closest("#sshPickerMenu") && !e.target.closest("#sshNewBtn")) {
    closeSshPickerMenu();
  }
});

function toggleSshServerPicker(ev) {
  if (ev) ev.stopPropagation();
  if (!state.servers.length) return;
  if (state.servers.length === 1) {
    openWebSsh(state.servers[0].id);
    return;
  }
  const menu = document.getElementById("sshPickerMenu");
  const btn = document.getElementById("sshNewBtn");
  if (!menu || !btn) return;
  if (menu.classList.contains("open")) {
    menu.classList.remove("open");
    return;
  }
  menu.innerHTML =
    `<div class="ssh-picker-title">选择客机开启新终端</div>` +
    state.servers
      .map(
        (srv) => `
      <button type="button" class="ssh-picker-item" onclick="closeSshPickerMenu(); openWebSsh(${srv.id});">
        <span style="display:inline-flex;align-items:center;gap:7px;font-weight:600;">
          <span class="ws-dot ${srv.status === "online" ? "connected" : ""}" style="width:7px;height:7px;"></span>
          ${esc(srv.name)}
        </span>
        <span class="mono" style="font-size:11px;color:var(--text-muted);">${esc(srv.host)}</span>
      </button>`
      )
      .join("");

  const rect = btn.getBoundingClientRect();
  menu.classList.add("open");
  const mRect = menu.getBoundingClientRect();
  let left = rect.right - mRect.width;
  if (left < 10) left = rect.left;
  menu.style.left = `${left}px`;
  menu.style.top = `${rect.bottom + 6}px`;
}

function renderSshTabs() {
  const bar = document.getElementById("sshTabsBar");
  if (!bar) return;
  const active = getActiveSshSession();
  const tabsHtml = state.sshSessions
    .map(
      (s) => `
      <div class="ssh-tab ${s.id === state.activeSshTabId ? "active" : ""}" onclick="switchSshTab(${s.id})">
        <span class="ws-dot ${s.connected ? "connected" : ""}" style="width:6px;height:6px;"></span>
        <span>${esc(s.label)}</span>
        <button class="ssh-tab-close" onclick="disconnectSshTab(${s.id}, event)" title="断开并关闭此终端">&times;</button>
      </div>`
    )
    .join("");

  const caretSvg = state.servers.length > 1
    ? `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`
    : "";
  const addGroup = state.servers.length
    ? `<div class="ssh-new-group">
        <button type="button" class="ssh-add-btn" id="sshNewBtn" onclick="toggleSshServerPicker(event)">+ 新建终端 ${caretSvg}</button>
      </div>`
    : "";
  bar.innerHTML = `<div class="ssh-tabs-scroll" id="sshTabsScroll">${tabsHtml}</div>${addGroup}`;

  const scrollEl = document.getElementById("sshTabsScroll");
  if (scrollEl) {
    scrollEl.addEventListener("wheel", (e) => {
      if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
        e.preventDefault();
        scrollEl.scrollLeft += e.deltaY;
      }
    }, { passive: false });
  }

  if (active) {
    document.getElementById("sshModalTitle").textContent = `SSH 终端 - ${active.label}`;
    document.getElementById("sshModalStatus").textContent = active.statusText;
    const term = document.getElementById("sshTerminal");
    term.textContent = active.vt.render();
    term.scrollTop = term.scrollHeight;
  } else {
    document.getElementById("sshModalTitle").textContent = "SSH 终端";
    document.getElementById("sshModalStatus").textContent = "当前无活跃终端";
    document.getElementById("sshTerminal").textContent = "";
  }
  updateActiveSshIndicator();
}

function isSshSessionReady(sess) {
  if (!sess || !sess.connected) return false;
  if (sess.transport === "http") return !!sess.httpSessionId;
  return !!(sess.ws && sess.ws.readyState === WebSocket.OPEN);
}

function clearSshReconnectTimer(sess) {
  if (sess && sess.reconnectTimer) {
    clearTimeout(sess.reconnectTimer);
    sess.reconnectTimer = null;
  }
}

function scheduleSshAutoReconnect(sess, reason) {
  if (!sess || sess.closedByUser) return;
  if (sess.reconnectTimer) return;
  sess.connected = false;
  sess.reconnectAttempt = (sess.reconnectAttempt || 0) + 1;
  const delayMs = sess.reconnectAttempt === 1 ? 2000 : sess.reconnectAttempt === 2 ? 3500 : 5000;
  sess.statusText = `${reason || "SSH 连接已断开"}，${Math.round(delayMs / 1000)} 秒后自动重连...`;
  renderSshTabs();
  sess.reconnectTimer = setTimeout(() => {
    sess.reconnectTimer = null;
    if (sess.closedByUser) return;
    connectSshSession(sess, true);
  }, delayMs);
}

async function startHttpSshSession(sess, isReconnect = false) {
  if (sess.closedByUser) return;
  clearSshReconnectTimer(sess);
  sess.transport = "http";
  if (sess.ws) {
    try {
      sess.ws.onopen = null;
      sess.ws.onmessage = null;
      sess.ws.onclose = null;
      sess.ws.onerror = null;
      sess.ws.close();
    } catch {}
    sess.ws = null;
  }
  sess.statusText = isReconnect ? "正在自动恢复 SSH 会话..." : "正在通过 HTTPS 代理建立 SSH 会话...";
  renderSshTabs();

  try {
    const res = await api("/api/ssh/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        server_id: sess.serverId,
        cols: 120,
        rows: 32,
        session_key: sess.sessionKey,
      }),
    });
    if (sess.closedByUser) {
      api(`/api/ssh/sessions/${res.session_id}/close`, { method: "POST" }).catch(() => {});
      return;
    }
    sess.httpSessionId = res.session_id;
    sess.connected = true;
    sess.reconnectAttempt = 0;
    sess.statusText = res.message || "已连接 [HTTPS 代理模式]";
    renderSshTabs();
    if (state.activeSshTabId === sess.id) {
      document.getElementById("sshTerminal").focus();
    }
    pollHttpSshLoop(sess);
  } catch (err) {
    sess.connected = false;
    scheduleSshAutoReconnect(sess, err.message || "SSH 连接失败");
  }
}

async function pollHttpSshLoop(sess) {
  if (sess.httpPolling) return;
  sess.httpPolling = true;
  let consecutiveNetErr = 0;
  try {
    while (!sess.closedByUser && sess.transport === "http" && sess.httpSessionId) {
      let res;
      try {
        res = await api(`/api/ssh/sessions/${sess.httpSessionId}/poll?timeout=1.2`);
        consecutiveNetErr = 0;
      } catch (err) {
        if (sess.closedByUser) break;
        consecutiveNetErr++;
        if (consecutiveNetErr >= 4) {
          sess.httpSessionId = null;
          scheduleSshAutoReconnect(sess, "网络短暂中断");
          break;
        }
        await new Promise((r) => setTimeout(r, 900));
        continue;
      }
      if (res && res.output) {
        sess.vt.feed(res.output);
        if (state.activeSshTabId === sess.id) {
          const term = document.getElementById("sshTerminal");
          term.textContent = sess.vt.render();
          term.scrollTop = term.scrollHeight;
        }
      }
      if (res && res.closed) {
        sess.connected = false;
        sess.httpSessionId = null;
        if (!sess.closedByUser) {
          scheduleSshAutoReconnect(sess, res.error ? `SSH 已断开: ${res.error}` : "SSH 连接已断开");
        }
        break;
      }
    }
  } finally {
    sess.httpPolling = false;
  }
}

function connectSshSession(sess, isReconnect = false) {
  if (!sess || sess.closedByUser) return;
  clearSshReconnectTimer(sess);
  sess.connected = false;
  sess.statusText = isReconnect ? "正在自动恢复 SSH 会话..." : "正在建立 SSH 会话...";
  renderSshTabs();

  // If live WS is already known unavailable (HTTP fallback mode), go straight to HTTPS PTY mode
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    startHttpSshSession(sess, isReconnect);
    return;
  }

  sess.transport = "ws";
  if (sess.ws) {
    try {
      sess.ws.onopen = null;
      sess.ws.onmessage = null;
      sess.ws.onclose = null;
      sess.ws.onerror = null;
      sess.ws.close();
    } catch {}
    sess.ws = null;
  }

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}${appUrl(`/ws/ssh/${sess.serverId}`)}?token=${encodeURIComponent(state.token)}&cols=120&rows=32&session_key=${encodeURIComponent(sess.sessionKey)}`;
  const ws = new WebSocket(url);
  sess.ws = ws;

  let wsEverConnected = false;
  const fallbackTimer = setTimeout(() => {
    if (!wsEverConnected && !sess.closedByUser && sess.transport === "ws" && sess.ws === ws) {
      startHttpSshSession(sess, isReconnect);
    }
  }, 2500);

  ws.onmessage = (e) => {
    if (sess.ws !== ws) return;
    try {
      const msg = JSON.parse(e.data);
      if (msg.type === "ping") return;
      if (msg.type === "output") {
        sess.vt.feed(msg.data || "");
        if (state.activeSshTabId === sess.id) {
          const term = document.getElementById("sshTerminal");
          term.textContent = sess.vt.render();
          term.scrollTop = term.scrollHeight;
        }
      } else if (msg.type === "status") {
        clearTimeout(fallbackTimer);
        wsEverConnected = true;
        sess.connected = !!msg.connected;
        if (sess.connected) {
          sess.reconnectAttempt = 0;
          sess.statusText = msg.message || "";
          renderSshTabs();
          if (state.activeSshTabId === sess.id) {
            document.getElementById("sshTerminal").focus();
          }
        } else if (!sess.closedByUser) {
          scheduleSshAutoReconnect(sess, msg.message || "SSH 连接已断开");
        }
      } else if (msg.type === "error") {
        clearTimeout(fallbackTimer);
        wsEverConnected = true;
        sess.connected = false;
        if (!sess.closedByUser) {
          scheduleSshAutoReconnect(sess, msg.message || "连接异常");
        }
      }
    } catch {}
  };

  ws.onclose = () => {
    clearTimeout(fallbackTimer);
    if (sess.ws !== ws) return;
    if (!wsEverConnected && !sess.closedByUser && sess.transport === "ws") {
      startHttpSshSession(sess, isReconnect);
      return;
    }
    if (sess.transport === "ws" && !sess.closedByUser) {
      scheduleSshAutoReconnect(sess, "SSH 连接已断开");
    }
  };

  ws.onerror = () => {
    clearTimeout(fallbackTimer);
    if (sess.ws !== ws) return;
    if (!wsEverConnected && !sess.closedByUser && sess.transport === "ws") {
      startHttpSshSession(sess, isReconnect);
    }
  };
}

function openWebSsh(serverId, ev) {
  if (ev) ev.stopPropagation();
  const srv = state.servers.find((s) => s.id === serverId);
  const tabId = state.sshSeq++;
  const sameCount = state.sshSessions.filter((s) => s.serverId === serverId).length + 1;
  const label = srv ? `${srv.name} #${sameCount}` : `Server-${serverId} #${sameCount}`;
  const sessionKey = `cp_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;

  const sess = {
    id: tabId,
    serverId,
    label,
    sessionKey,
    transport: "ws",
    ws: null,
    httpSessionId: null,
    httpPolling: false,
    reconnectTimer: null,
    reconnectAttempt: 0,
    inputQueue: Promise.resolve(),
    closedByUser: false,
    vt: createVtScreen(2500),
    connected: false,
    statusText: "正在建立 SSH 会话...",
  };
  state.sshSessions.push(sess);
  state.activeSshTabId = tabId;
  openModal("sshModal");
  connectSshSession(sess, false);
}

function switchSshTab(tabId) {
  state.activeSshTabId = tabId;
  renderSshTabs();
  document.getElementById("sshTerminal").focus();
}

function showWebSshModal() {
  if (!state.activeSshTabId && state.sshSessions.length) {
    state.activeSshTabId = state.sshSessions[0].id;
  }
  openModal("sshModal");
  renderSshTabs();
}

function hideWebSshModal() {
  // Minimize only — keep all background SSH sessions alive!
  closeModal("sshModal");
  updateActiveSshIndicator();
}

function disconnectSshTab(tabId, ev) {
  if (ev) ev.stopPropagation();
  const idx = state.sshSessions.findIndex((s) => s.id === tabId);
  if (idx < 0) return;
  const sess = state.sshSessions[idx];
  sess.closedByUser = true;
  clearSshReconnectTimer(sess);
  if (sess.ws) {
    try {
      sess.ws.onclose = null;
      sess.ws.onerror = null;
      sess.ws.close();
    } catch {}
  }
  if (sess.httpSessionId) {
    const sid = sess.httpSessionId;
    sess.httpSessionId = null;
    api(`/api/ssh/sessions/${sid}/close`, { method: "POST" }).catch(() => {});
  }
  if (sess.sessionKey) {
    api("/api/ssh/persistent/kill", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server_id: sess.serverId, session_key: sess.sessionKey }),
    }).catch(() => {});
  }
  state.sshSessions.splice(idx, 1);
  if (state.activeSshTabId === tabId) {
    state.activeSshTabId = state.sshSessions.length ? state.sshSessions[Math.max(0, idx - 1)].id : null;
  }
  renderSshTabs();
  if (!state.sshSessions.length) {
    closeModal("sshModal");
  }
}

function disconnectActiveSshTab() {
  if (state.activeSshTabId !== null) {
    disconnectSshTab(state.activeSshTabId);
  } else {
    closeModal("sshModal");
  }
}

function closeAllSshSessions() {
  for (const s of state.sshSessions) {
    s.closedByUser = true;
    clearSshReconnectTimer(s);
    if (s.ws) {
      try {
        s.ws.onclose = null;
        s.ws.onerror = null;
        s.ws.close();
      } catch {}
    }
    if (s.httpSessionId) {
      const sid = s.httpSessionId;
      s.httpSessionId = null;
      api(`/api/ssh/sessions/${sid}/close`, { method: "POST" }).catch(() => {});
    }
    if (s.sessionKey) {
      api("/api/ssh/persistent/kill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ server_id: s.serverId, session_key: s.sessionKey }),
      }).catch(() => {});
    }
  }
  state.sshSessions = [];
  state.activeSshTabId = null;
  updateActiveSshIndicator();
  closeModal("sshModal");
}

function sendSshRaw(data) {
  const active = getActiveSshSession();
  if (!isSshSessionReady(active)) return;
  if (active.transport === "http") {
    const sid = active.httpSessionId;
    active.inputQueue = active.inputQueue.then(() =>
      api(`/api/ssh/sessions/${sid}/input`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      }).catch(() => {})
    );
  } else if (active.ws && active.ws.readyState === WebSocket.OPEN) {
    active.ws.send(JSON.stringify({ type: "input", data }));
  }
}

function sendSshControl(seq) {
  sendSshRaw(seq);
  document.getElementById("sshTerminal").focus();
}

function sendSshLine() {
  const inp = document.getElementById("sshCmdInput");
  if (!inp) return;
  sendSshRaw(inp.value + "\r");
  inp.value = "";
}

function clearSshScreen() {
  const active = getActiveSshSession();
  if (active) active.vt.clear();
  document.getElementById("sshTerminal").textContent = "";
  sendSshRaw("\x0c");
}

document.getElementById("sshCmdInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    sendSshLine();
  }
});

document.getElementById("sshTerminal").addEventListener("keydown", (e) => {
  const active = getActiveSshSession();
  if (!isSshSessionReady(active)) return;
  if (e.metaKey) return;
  if (e.ctrlKey && e.key.length === 1) {
    const code = e.key.toUpperCase().charCodeAt(0) - 64;
    if (code >= 1 && code <= 26) {
      e.preventDefault();
      sendSshRaw(String.fromCharCode(code));
      return;
    }
  }
  const keyMap = {
    Enter: "\r",
    Backspace: "\x7f",
    Delete: "\x1b[3~",
    Home: "\x1b[H",
    End: "\x1b[F",
    Tab: "\t",
    Escape: "\x1b",
    ArrowUp: "\x1b[A",
    ArrowDown: "\x1b[B",
    ArrowRight: "\x1b[C",
    ArrowLeft: "\x1b[D",
  };
  if (keyMap[e.key]) {
    e.preventDefault();
    sendSshRaw(keyMap[e.key]);
  } else if (e.key.length === 1 && !e.altKey && !e.ctrlKey) {
    e.preventDefault();
    sendSshRaw(e.key);
  }
});

document.getElementById("sshTerminal").addEventListener("paste", (e) => {
  const active = getActiveSshSession();
  if (!isSshSessionReady(active)) return;
  e.preventDefault();
  const text = (e.clipboardData || window.clipboardData).getData("text");
  if (text) sendSshRaw(text);
});

/* ---------------- Auth ---------------- */
function showAuthOverlay() {
  state.user = null;
  document.documentElement.classList.remove("authed");
  document.documentElement.classList.add("needs-auth");
  document.getElementById("authOverlay").classList.add("open");
}

function hideAuthOverlay() {
  document.documentElement.classList.remove("needs-auth");
  document.documentElement.classList.add("authed");
  document.getElementById("authOverlay").classList.remove("open");
}

function applyLoggedInUser(user) {
  state.user = user;
  const displayName = user.display_name || user.username || "-";
  document.getElementById("curUserName").textContent = displayName;
  const avatarEl = document.getElementById("curUserAvatar");
  if (avatarEl) avatarEl.textContent = displayName.trim().charAt(0).toUpperCase() || "U";
  const roleEl = document.getElementById("curUserRole");
  roleEl.textContent = user.role === "admin" ? "管理员" : "普通成员";
  roleEl.style.color = user.role === "admin" ? "#c4b5fd" : "#67e8f9";
  document.getElementById("navUsersBtn").style.display = user.role === "admin" ? "flex" : "none";
  state.serverSortMode = (user.preferences && user.preferences.server_sort_mode) || "custom";
  updateServerExpirySortHeader();
  hideAuthOverlay();
}

async function submitLogin(e) {
  e.preventDefault();
  await withFormSubmit(e.target, async () => {
    try {
      const res = await api("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("loginUser").value.trim(),
          password: document.getElementById("loginPass").value,
        }),
      });
      state.token = res.token;
      localStorage.setItem("cp_token", res.token);
      document.getElementById("loginPass").value = "";
      applyLoggedInUser(res.user);
      toast(`欢迎回来，${res.user.display_name || res.user.username}`, "success");
      connectWebSocket();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

async function doLogout() {
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch {}
  disconnectWebSocket();
  closeAllSshSessions();
  state.token = "";
  localStorage.removeItem("cp_token");
  showAuthOverlay();
}

async function submitChangePassword(e) {
  e.preventDefault();
  try {
    await api("/api/auth/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        old_password: document.getElementById("oldPass").value,
        new_password: document.getElementById("newPass").value,
      }),
    });
    document.getElementById("passwordForm").reset();
    closeModal("passwordModal");
    toast("密码修改成功", "success");
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- Navigation & Mobile Drawer ---------------- */
const VIEW_TITLES = {
  dashboard: "集群总览",
  servers: "算力管理",
  groups: "资源组",
  tasks: "训练任务",
  occupancy: "空闲占用",
  llm: "大模型接入",
  mcp: "MCP 与密钥",
  audit: "操作日志",
  users: "用户管理",
};

function toggleMobileSidebar(force) {
  const sb = document.getElementById("sidebar");
  const bd = document.getElementById("sidebarBackdrop");
  if (!sb || !bd) return;
  const open = typeof force === "boolean" ? force : !sb.classList.contains("open");
  sb.classList.toggle("open", open);
  bd.classList.toggle("open", open);
}

function closeMobileSidebar() {
  toggleMobileSidebar(false);
}

function switchView(view) {
  if (!view || !document.getElementById(`view-${view}`)) return;
  state.activeView = view;
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".mb-nav-btn").forEach((b) => {
    if (b.dataset.more) {
      b.classList.toggle("active", ["llm", "mcp", "audit", "users"].includes(view));
    } else {
      b.classList.toggle("active", b.dataset.view === view);
    }
  });
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.getElementById(`view-${view}`).classList.add("active");
  const mTitle = document.getElementById("mobilePageTitle");
  if (mTitle) mTitle.textContent = VIEW_TITLES[view] || "ClusterPilot";
  closeMobileSidebar();

  if (view === "servers") {
    loadColabAccounts();
  } else if (view === "groups") {
    loadResourceGroups();
  } else if (view === "llm") {
    loadLlmView();
  } else if (view === "mcp") {
    loadMcpInfo();
    loadMcpKeys();
  }
  if (view === "occupancy") loadGlobalOccupancy();
  if (view === "audit") loadAuditLogs();
  if (view === "users") loadUsers();
}

document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

function setTaskServerFilter(serverId) {
  state.taskServerFilter = serverId ? String(serverId) : "";
  state.tasksVisibleLimit = 30;
  const sel = document.getElementById("taskServerFilter");
  if (sel && sel.value !== state.taskServerFilter) sel.value = state.taskServerFilter;
  renderTasks();
}

function syncTaskServerFilterOptions() {
  const userWrap = document.getElementById("ssTaskUser");
  if (userWrap) {
    const isAdmin = !!(state.user && state.user.role === "admin");
    userWrap.style.display = isAdmin ? "inline-block" : "none";
    if (isAdmin) {
      if ((!state.users || !state.users.length) && !state._loadingUsers) {
        state._loadingUsers = true;
        api("/api/users").then((u) => { state.users = u || []; syncTaskServerFilterOptions(); syncAuditUserFilter(); }).catch(() => {}).finally(() => { state._loadingUsers = false; });
      }
      const userMap = new Map();
      (state.users || []).forEach((u) => userMap.set(u.username, u.display_name || u.username));
      (state.tasks || []).forEach((t) => {
        if (t.created_by_username && !userMap.has(t.created_by_username)) {
          userMap.set(t.created_by_username, t.created_by_display_name || t.created_by_username);
        }
      });
      const userOpts = Array.from(userMap.entries())
        .sort((a, b) => a[1].localeCompare(b[1]))
        .map(([uname, dname]) => ({ value: uname, label: dname, sub: dname !== uname ? uname : "" }));
      renderSearchSelect("ssTaskUser", {
        multiple: true,
        placeholder: "全部用户",
        options: userOpts,
        values: state.taskUserFilters || [],
        onChange: (vals) => {
          state.taskUserFilters = vals || [];
          state.taskVisibleLimit = 30;
          renderTasks();
        },
      });
    }
  }
  const srvWrap = document.getElementById("ssTaskServer");
  if (srvWrap) {
    const rgOpts = (state.resourceGroups || []).map((g) => ({
      value: `rg:${g.id}`,
      label: `资源组 · ${g.name}`,
      sub: `${(g.server_ids || []).length} 节点`,
    }));
    const srvOpts = (state.servers || []).map((s) => ({
      value: String(s.id),
      label: s.name,
      sub: s.host || "",
    }));
    renderSearchSelect("ssTaskServer", {
      multiple: true,
      placeholder: "全部算力 / 资源组",
      options: [...rgOpts, ...srvOpts],
      values: state.taskServerFilters || [],
      onChange: (vals) => {
        state.taskServerFilters = vals || [];
        state.taskVisibleLimit = 30;
        renderTasks();
      },
    });
  }
}

function openServerHistoryTasks(serverId) {
  closeServerDetail();
  state.taskFilter = "";
  state.taskServerFilters = [String(serverId)];
  state.taskVisibleLimit = 30;
  document.querySelectorAll("#taskFilterBar .chip").forEach((c) => {
    c.classList.toggle("active", (c.dataset.status || "") === "");
  });
  syncTaskServerFilterOptions();
  switchView("tasks");
  renderTasks();
}

function setTaskUserFilter(val) {
  state.taskUserFilter = val || "";
  state.taskVisibleLimit = 30;
  renderTasks();
}

function getFilteredTasks() {
  const isAdmin = !!(state.user && state.user.role === "admin");
  const curUser = state.user ? state.user.username : "";
  const uFilters = state.taskUserFilters || [];
  const sFilters = state.taskServerFilters || [];
  return (state.tasks || []).filter((t) => {
    if (!isAdmin && curUser && t.created_by_username !== curUser) return false;
    if (isAdmin && uFilters.length && !uFilters.includes(t.created_by_username)) return false;
    if (state.taskFilter && t.status !== state.taskFilter) return false;
    if (sFilters.length) {
      const sid = String(t.assigned_server_id || t.server_id || "");
      const matched = sFilters.some((f) => {
        if (f.startsWith("rg:")) {
          const gid = Number(f.slice(3));
          const grp = (state.resourceGroups || []).find((g) => g.id === gid);
          const sids = new Set((grp && grp.server_ids) || []);
          return sid && sids.has(Number(sid));
        }
        return sid === f;
      });
      if (!matched) return false;
    }
    return true;
  });
}

document.getElementById("taskFilterBar").addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (!chip) return;
  state.taskFilter = chip.dataset.status || "";
  state.taskVisibleLimit = 30;
  document.querySelectorAll("#taskFilterBar .chip").forEach((c) => c.classList.remove("active"));
  chip.classList.add("active");
  renderTasks();
  const box = document.getElementById("tasksScrollBox");
  if (box) box.scrollTop = 0;
});

async function loadGlobalOccupancy() {
  try {
    state.globalOccupancy = await api("/api/settings/occupancy");
    renderGlobalOccupancy();
    renderOccupancyServers();
  } catch (err) {
    toast(`加载占用配置失败: ${err.message}`, "error");
  }
}

async function bootstrapServerEnv(serverId) {
  toast("正在自检客机 Python 与 CUDA Driver (libcuda.so.1) 环境...");
  try {
    const res = await api(`/api/servers/${serverId}/bootstrap`, { method: "POST" });
    toast(res.message, res.ok ? "success" : "error");
    if (state.activeView === "occupancy") {
      setTimeout(renderOccupancyServers, 400);
    }
  } catch (err) {
    toast(`环境配置失败: ${err.message}`, "error");
  }
}

/* ---------------- GPU Cards Helper (supports heterogeneous multi-GPU models) ---------------- */
function shortGpuModel(name) {
  return String(name || "GPU")
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^GeForce\s+/i, "")
    .replace(/^Tesla\s+/i, "")
    .trim();
}

function formatGpuModelSummary(gpus) {
  if (!gpus || !gpus.length) return "CPU 节点";
  const counts = new Map();
  for (const g of gpus) {
    const m = shortGpuModel(g.name);
    counts.set(m, (counts.get(m) || 0) + 1);
  }
  return Array.from(counts.entries())
    .map(([model, cnt]) => `${cnt}× ${model}`)
    .join(" + ");
}

function renderGpuItemHtml(g) {
  const utilPct = Math.max(0, Math.min(100, Number(g.util_percent || 0)));
  const vramPct = g.mem_total_mb ? Math.round((g.mem_used_mb / g.mem_total_mb) * 100) : 0;
  return `
    <div class="gpu-item">
      <div class="gpu-top">
        <span class="gpu-name">GPU ${g.index}: ${esc(g.name)}</span>
        <span class="gpu-meta">${g.temperature_c}°C · ${g.power_w}W</span>
      </div>
      <div style="margin-bottom:6px;">
        <div class="meter-head">
          <span>算力利用率</span>
          <strong>${utilPct}%</strong>
        </div>
        <div class="meter-bar"><div class="meter-fill gpu-util" style="width:${utilPct}%"></div></div>
      </div>
      <div>
        <div class="meter-head">
          <span>显存 ${g.mem_used_mb} / ${g.mem_total_mb} MB</span>
          <strong>${vramPct}%</strong>
        </div>
        <div class="meter-bar"><div class="meter-fill gpu" style="width:${vramPct}%"></div></div>
      </div>
    </div>`;
}

function renderDashboardGpusHtml(gpus) {
  if (!gpus || !gpus.length) {
    return `<div style="font-size:12px;color:var(--text-muted);margin-top:8px;">未检测到 NVIDIA GPU（纯 CPU 节点）</div>`;
  }
  if (gpus.length === 1) {
    return `<div class="gpu-list">${renderGpuItemHtml(gpus[0])}</div>`;
  }
  const avgUtil = Math.round(gpus.reduce((a, g) => a + Number(g.util_percent || 0), 0) / gpus.length);
  const usedGb = (gpus.reduce((a, g) => a + Number(g.mem_used_mb || 0), 0) / 1024).toFixed(1);
  const totalGb = (gpus.reduce((a, g) => a + Number(g.mem_total_mb || 0), 0) / 1024).toFixed(0);
  const summaryText = formatGpuModelSummary(gpus);
  const isHeterogeneous = new Set(gpus.map((g) => shortGpuModel(g.name))).size > 1;

  const cards = gpus
    .map((g) => {
      const u = Math.max(0, Math.min(100, Number(g.util_percent || 0)));
      const v = g.mem_total_mb ? Math.round((g.mem_used_mb / g.mem_total_mb) * 100) : 0;
      const cardTitle = isHeterogeneous ? `G${g.index} · ${shortGpuModel(g.name)}` : `GPU ${g.index}`;
      return `
      <div class="gpu-mini-card">
        <div class="gpu-mini-head">
          <strong class="truncate" style="max-width:110px;" data-full="GPU ${g.index}: ${esc(g.name)}">${esc(cardTitle)}</strong>
          <span class="mono" style="color:var(--text-muted);">${g.temperature_c}°C · ${g.power_w}W</span>
        </div>
        <div class="gpu-mini-row">
          <span style="width:26px;">算力</span>
          <div class="bar-track"><div class="meter-fill gpu-util" style="width:${u}%"></div></div>
          <span class="mono" style="width:30px;text-align:right;color:var(--text);">${u}%</span>
        </div>
        <div class="gpu-mini-row">
          <span style="width:26px;">显存</span>
          <div class="bar-track"><div class="meter-fill gpu" style="width:${v}%"></div></div>
          <span class="mono" style="width:30px;text-align:right;color:var(--text);">${v}%</span>
        </div>
      </div>`;
    })
    .join("");

  return `
    <div class="gpu-summary-bar">
      <strong class="truncate" style="max-width:190px;" data-full="${esc(summaryText)}">${esc(summaryText)}</strong>
      <span class="mono">均算力 ${avgUtil}% · 总显存 ${usedGb}/${totalGb}G</span>
    </div>
    <div class="gpu-mini-grid">${cards}</div>`;
}

/* ---------------- Server Detail Modal ---------------- */
async function openServerDetail(serverId) {
  state.detailServerId = serverId;
  state.detailData = null;
  const srv = state.servers.find((s) => s.id === serverId);
  document.getElementById("detailModalTitle").textContent = srv ? `客机详情 - ${srv.name}` : `客机 #${serverId}`;
  document.getElementById("detailModalSub").textContent = srv ? `${srv.username}@${srv.host}:${srv.port}` : "";
  document.getElementById("detailSshBtn").onclick = () => openWebSsh(serverId);
  const upBtn = document.getElementById("detailUploadBtn");
  if (upBtn) upBtn.onclick = () => openServerUploadModal(serverId);
  const histBtn = document.getElementById("detailHistoryTasksBtn");
  if (histBtn) histBtn.onclick = () => openServerHistoryTasks(serverId);
  document.getElementById("detailCharts").innerHTML = `<div style="color:var(--text-muted);font-size:13px;">正在拉取实时曲线与进程...</div>`;
  document.getElementById("detailProcessesBody").innerHTML = `<tr><td colspan="9" class="empty-state">加载中...</td></tr>`;
  openModal("serverDetailModal");

  sendWs({ type: "subscribe_server", server_id: serverId });
  try {
    const detail = await api(`/api/servers/${serverId}/detail`);
    if (state.detailServerId === serverId) {
      state.detailData = detail;
      renderServerDetail();
    }
  } catch (err) {
    toast(`加载客机详情失败: ${err.message}`, "error");
  }
}

function closeServerDetail() {
  state.detailServerId = null;
  state.detailData = null;
  sendWs({ type: "subscribe_server", server_id: null });
  closeModal("serverDetailModal");
}

function renderSvgChart(title, points, color, unit = "%") {
  const latest = points.length ? Number(points[points.length - 1]).toFixed(1) : "0.0";
  const w = 300;
  const h = 90;
  const pad = 6;
  let pathD = "";
  let areaD = "";

  if (points.length === 1) {
    const y = h - pad - (Math.max(0, Math.min(100, points[0])) / 100) * (h - pad * 2);
    pathD = `M ${pad} ${y} L ${w - pad} ${y}`;
    areaD = `${pathD} L ${w - pad} ${h - pad} L ${pad} ${h - pad} Z`;
  } else if (points.length > 1) {
    const coords = points.map((v, i) => {
      const x = pad + (i / (points.length - 1)) * (w - pad * 2);
      const clamped = Math.max(0, Math.min(100, Number(v || 0)));
      const y = h - pad - (clamped / 100) * (h - pad * 2);
      return [x.toFixed(1), y.toFixed(1)];
    });
    pathD = coords.map((c, i) => `${i === 0 ? "M" : "L"} ${c[0]} ${c[1]}`).join(" ");
    areaD = `${pathD} L ${coords[coords.length - 1][0]} ${h - pad} L ${coords[0][0]} ${h - pad} Z`;
  }

  return `
    <div class="chart-box">
      <div class="chart-head">
        <span>${esc(title)}</span>
        <strong style="color:${color};">${latest}${unit}</strong>
      </div>
      <svg class="chart-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <line x1="0" y1="${h * 0.25}" x2="${w}" y2="${h * 0.25}" stroke="#1f2937" stroke-dasharray="3 3" />
        <line x1="0" y1="${h * 0.5}" x2="${w}" y2="${h * 0.5}" stroke="#1f2937" stroke-dasharray="3 3" />
        <line x1="0" y1="${h * 0.75}" x2="${w}" y2="${h * 0.75}" stroke="#1f2937" stroke-dasharray="3 3" />
        ${areaD ? `<path d="${areaD}" fill="${color}" fill-opacity="0.14" />` : ""}
        ${pathD ? `<path d="${pathD}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" />` : ""}
      </svg>
    </div>`;
}

function renderServerDetail() {
  const d = state.detailData;
  if (!d || !d.server) return;
  const srv = d.server;
  const hist = d.history || [];

  document.getElementById("detailModalTitle").innerHTML =
    `${esc(srv.name)} ${badgeHtml(srv.status)} ${releaseBadgeHtml(srv)}`;
  document.getElementById("detailModalSub").textContent =
    `${srv.username}@${srv.host}:${srv.port} · 运行任务 ${srv.active_tasks || 0}`;

  const offlineBox = document.getElementById("detailOfflineNotice");
  const onlineSection = document.getElementById("detailOnlineSection");
  if (srv.status !== "online") {
    offlineBox.style.display = "block";
    offlineBox.innerHTML = `客机当前已离线，不展示过期监控数据。${srv.last_error ? `<div style="color:#f87171;margin-top:6px;">${esc(srv.last_error)}</div>` : ""}`;
    onlineSection.style.display = "none";
    return;
  }
  offlineBox.style.display = "none";
  onlineSection.style.display = "block";

  // 1. Live SVG Curves
  document.getElementById("detailCharts").innerHTML =
    renderSvgChart("CPU 利用率", hist.map((x) => x.cpu_percent), "#3b82f6") +
    renderSvgChart("内存利用率", hist.map((x) => x.mem_percent), "#f59e0b") +
    renderSvgChart("GPU 平均算力", hist.map((x) => x.gpu_util_avg), "#10b981") +
    renderSvgChart("GPU 平均显存", hist.map((x) => x.gpu_mem_percent), "#8b5cf6");

  // 2. GPUs (2-column grid for multi-GPU servers)
  const gpus = (srv.last_metrics && srv.last_metrics.gpus) || [];
  const gpuContainerCls = gpus.length > 1 ? "gpu-grid-2" : "gpu-list";
  document.getElementById("detailGpus").innerHTML = gpus.length
    ? `<div class="${gpuContainerCls}" style="margin-top:0;">${gpus.map(renderGpuItemHtml).join("")}</div>`
    : `<div style="font-size:12px;color:var(--text-muted);">未检测到 NVIDIA GPU</div>`;

  // 3. Managed Training Tasks
  const srvTasks = state.tasks.filter(
    (t) => (t.assigned_server_id === srv.id || t.server_id === srv.id) && ["running", "paused", "uploading", "queued"].includes(t.status)
  );
  const tBody = document.getElementById("detailTasksBody");
  if (!srvTasks.length) {
    tBody.innerHTML = `<tr><td colspan="6" class="empty-state" style="padding:18px;">当前无平台下发的运行中训练任务</td></tr>`;
  } else {
    tBody.innerHTML = srvTasks
      .map((t) => {
        const ru = t.resource_usage || {};
        return `
        <tr>
          <td><strong>#${t.id} ${esc(t.name)}</strong></td>
          <td>${badgeHtml(t.status)}</td>
          <td class="mono">${esc(t.allocated_gpus || "CPU")}</td>
          <td class="mono">CPU ${ru.cpu_percent ?? 0}% · RAM ${ru.rss_mb ?? 0}MB · VRAM ${ru.gpu_mem_mb ?? 0}MB</td>
          <td>${esc(t.created_by_display_name || t.created_by_username || "-")}</td>
          <td>
            <div class="action-row">
              ${t.status === "running" ? `<button class="btn btn-xs btn-warning" onclick="controlTask(${t.id}, 'pause')">暂停</button>` : ""}
              ${t.status === "paused" ? `<button class="btn btn-xs btn-success" onclick="controlTask(${t.id}, 'resume')">恢复</button>` : ""}
              <button class="btn btn-xs btn-danger" onclick="controlTask(${t.id}, 'stop')">停止</button>
              <button class="btn btn-xs" onclick="openTaskLogs(${t.id})">日志</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // 4. Background OS Processes
  document.getElementById("detailProcError").textContent = d.proc_error ? `错误: ${d.proc_error}` : "";
  const procs = d.processes || [];
  const pBody = document.getElementById("detailProcessesBody");
  if (!procs.length) {
    pBody.innerHTML = `<tr><td colspan="10" class="empty-state" style="padding:18px;">暂无进程数据</td></tr>`;
  } else {
    pBody.innerHTML = procs
      .map((p) => {
        const tagHtml = p.tag
          ? `<span class="badge ${p.tag.includes("占用") ? "badge-purple" : "badge-cyan"}">${esc(p.tag)}</span>`
          : `<span style="color:var(--text-muted);">-</span>`;
        const gpuUtil = Number(p.gpu_util_percent || 0);
        const gpuUtilCell = gpuUtil > 0
          ? `<span class="mono" style="color:#34d399;font-weight:600;">${gpuUtil}%</span>`
          : `<span class="mono" style="color:var(--text-muted);">0%</span>`;
        const gpuCell = p.gpu_mem_mb > 0
          ? `<span class="mono" style="color:#c4b5fd;font-weight:600;">${p.gpu_mem_mb} MB</span>`
          : `<span class="mono" style="color:var(--text-muted);">0</span>`;
        return `
        <tr>
          <td class="mono">${p.pid}</td>
          <td class="mono">${esc(p.user)}</td>
          <td>${tagHtml}</td>
          <td>${gpuUtilCell}</td>
          <td>${gpuCell}</td>
          <td class="mono">${p.cpu_percent}%</td>
          <td class="mono">${p.rss_mb} MB</td>
          <td class="mono">${esc(p.elapsed)}</td>
          <td><span class="mono truncate-cmd" data-full="${esc(p.command)}">${esc(p.command)}</span></td>
          <td>
            <div class="action-row">
              <button class="btn btn-xs btn-warning" onclick="killRemoteProcess(${srv.id}, ${p.pid}, false)">终止</button>
              <button class="btn btn-xs btn-danger" onclick="killRemoteProcess(${srv.id}, ${p.pid}, true)">强杀</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  const hBody = document.getElementById("detailHistoryBody");
  if (hBody) {
    const hist = d.task_history || [];
    if (!hist.length) {
      hBody.innerHTML = `<tr><td colspan="6" class="empty-state" style="padding:14px;">暂无历史任务记录</td></tr>`;
    } else {
      hBody.innerHTML = hist
        .map((t) => {
          const dur = t.started_at && t.finished_at && t.finished_at >= t.started_at
            ? fmtCompactDuration(t.finished_at - t.started_at)
            : t.started_at && t.status === "running"
            ? fmtCompactDuration(Math.max(0, Date.now() / 1000 - t.started_at))
            : "-";
          const cuTxt = Number(t.consumed_cu || 0) > 0 ? `${Number(t.consumed_cu).toFixed(2)} CU` : "-";
          return `
          <tr>
            <td><strong>#${t.id} ${esc(t.name)}</strong></td>
            <td>${esc(t.created_by_display_name || t.created_by_username || "-")}</td>
            <td>${badgeHtml(t.status)}</td>
            <td class="mono">${esc(dur)}</td>
            <td class="mono">${esc(cuTxt)}</td>
            <td><button type="button" class="btn btn-xs" onclick="openTaskLogs(${t.id})">输出</button></td>
          </tr>`;
        })
        .join("");
    }
  }
}

async function killRemoteProcess(serverId, pid, force) {
  const sigText = force ? "强制杀死 (SIGKILL)" : "终止 (SIGTERM)";
  if (!(await confirmAction({ title: "确认结束进程", message: `确定要向 PID ${pid} 发送 ${sigText} 吗？`, confirmText: "确认结束", danger: true }))) return;
  try {
    const res = await api(`/api/servers/${serverId}/processes/${pid}/kill?force=${force}`, { method: "POST" });
    toast(res.message, "success");
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ---------------- MCP & Personal Keys ---------------- */
function renderMcpSnippets() {
  const info = state.mcpInfo;
  if (!info) return;
  const keyPlaceholder = state.lastCreatedMcpKey || "<请先在上方生成个人 MCP Key>";
  const httpCfg = {
    mcpServers: {
      clusterpilot: {
        url: info.streamable_http_url,
        headers: {
          Authorization: `Bearer ${keyPlaceholder}`,
        },
      },
    },
  };
  document.getElementById("mcpHttpConfig").textContent = JSON.stringify(httpCfg, null, 2);

  const stdioCfg = {
    mcpServers: {
      clusterpilot: {
        command: "python3",
        args: ["-m", "app.mcp_stdio"],
        cwd: "/path/to/Task_Management",
        env: {
          CLUSTERPILOT_MCP_KEY: keyPlaceholder,
        },
      },
    },
  };
  document.getElementById("mcpStdioConfig").textContent = JSON.stringify(stdioCfg, null, 2);
}

async function loadMcpInfo() {
  try {
    const info = await api("/api/mcp/info");
    const publicBase = `${window.location.origin}${BASE_PATH}`.replace(/\/+$/, "");
    info.streamable_http_url = `${publicBase}/mcp`;
    info.sse_url = `${publicBase}/mcp/sse`;
    state.mcpInfo = info;
    document.getElementById("mcpHttpUrl").value = info.streamable_http_url;
    document.getElementById("mcpSseUrl").value = info.sse_url;
    renderMcpSnippets();

    document.getElementById("mcpToolsBody").innerHTML = info.tools
      .map(
        (t) => `
      <tr>
        <td class="mono" style="color:#93c5fd; font-weight:600;">${esc(t.name)}</td>
        <td style="white-space:normal;">${esc(t.description)}</td>
      </tr>`
      )
      .join("");
  } catch (err) {
    toast(`加载 MCP 信息失败: ${err.message}`, "error");
  }
}

async function loadMcpKeys() {
  try {
    state.mcpKeys = await api("/api/mcp-keys");
    const tbody = document.getElementById("mcpKeysBody");
    if (!state.mcpKeys.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">您尚未创建个人 MCP Key，点击右上角「+ 生成个人 Key」</td></tr>`;
      return;
    }
    const nowSec = Date.now() / 1000;
    tbody.innerHTML = state.mcpKeys
      .map((k) => {
        const isExpired = k.expires_at && Number(k.expires_at) < nowSec;
        const expiryHtml = k.expires_at
          ? `<span style="${isExpired ? "color:#f87171;" : ""}">${esc(fmtTime(k.expires_at))}${isExpired ? " 已过期" : ""}</span>`
          : "永久";
        return `
      <tr>
        <td style="font-weight:600;" title="${esc(k.name)}">${esc(k.name)}</td>
        <td class="mono">${esc(k.key_prefix)}</td>
        <td class="mono">${esc(fmtTime(k.created_at))}</td>
        <td class="mono">${esc(fmtTime(k.last_used_at))}</td>
        <td class="mono">${expiryHtml}</td>
        <td>
          <div class="action-row">
            <button class="btn btn-xs" onclick="openEditMcpKeyModal(${k.id})">编辑</button>
            <button class="btn btn-xs btn-danger" onclick="deleteMcpKey(${k.id}, '${esc(k.name)}')">吊销</button>
          </div>
        </td>
      </tr>`;
      })
      .join("");
  } catch (err) {
    toast(`加载 MCP Key 失败: ${err.message}`, "error");
  }
}

function openEditMcpKeyModal(id) {
  const key = (state.mcpKeys || []).find((k) => k.id === id);
  if (!key) return;
  document.getElementById("editMcpKeyId").value = String(key.id);
  document.getElementById("editMcpKeyName").value = key.name || "";
  document.getElementById("editMcpKeyExpiresAt").value = key.expires_at ? toLocalDatetimeInput(key.expires_at) : "";
  updateEditMcpKeyHint();
  openModal("editMcpKeyModal");
}

function setEditMcpKeyPreset(days) {
  const inp = document.getElementById("editMcpKeyExpiresAt");
  if (!days) {
    inp.value = "";
  } else {
    inp.value = toLocalDatetimeInput(Math.floor(Date.now() / 1000) + days * 86400);
  }
  updateEditMcpKeyHint();
}

function updateEditMcpKeyHint() {
  const val = (document.getElementById("editMcpKeyExpiresAt").value || "").trim();
  const hint = document.getElementById("editMcpKeyExpiryHint");
  if (!val) {
    hint.textContent = "当前设置：永久有效";
    return;
  }
  const ms = new Date(val).getTime();
  if (!Number.isFinite(ms)) {
    hint.textContent = "时间格式无效";
    return;
  }
  const ts = Math.floor(ms / 1000);
  const diffDays = Math.ceil((ts - Date.now() / 1000) / 86400);
  hint.textContent = diffDays > 0
    ? `将于 ${fmtTime(ts)} 过期，剩余约 ${diffDays} 天`
    : `将于 ${fmtTime(ts)} 过期，已早于当前时间`;
}

async function submitEditMcpKey(ev) {
  ev.preventDefault();
  const id = Number(document.getElementById("editMcpKeyId").value);
  const name = document.getElementById("editMcpKeyName").value.trim();
  if (!name) {
    toast("请输入密钥名称", "error");
    return;
  }
  const expStr = (document.getElementById("editMcpKeyExpiresAt").value || "").trim();
  const payload = { name };
  if (!expStr) {
    payload.clear_expiry = true;
  } else {
    const ms = new Date(expStr).getTime();
    if (!Number.isFinite(ms) || ms <= 0) {
      toast("到期时间格式无效", "error");
      return;
    }
    payload.expires_at = Math.floor(ms / 1000);
  }
  try {
    await api(`/api/mcp-keys/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    closeModal("editMcpKeyModal");
    await loadMcpKeys();
    toast("MCP Key 已更新", "success");
  } catch (err) {
    toast(`更新失败: ${err.message}`, "error");
  }
}

async function createMcpKey() {
  const name = document.getElementById("newMcpKeyName").value.trim() || `Key-${new Date().toLocaleDateString()}`;
  const daysRaw = document.getElementById("newMcpKeyDays").value.trim();
  const payload = { name };
  if (daysRaw) payload.expires_in_days = Number(daysRaw);

  try {
    const res = await api("/api/mcp-keys", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.lastCreatedMcpKey = res.key;
    const box = document.getElementById("newKeyReveal");
    box.style.display = "block";
    box.innerHTML = `
      <div style="font-weight:600;color:#34d399;margin-bottom:6px;">个人 MCP Key 已生成（明文仅展示一次，已自动填入下方配置示例）：</div>
      <div style="display:flex;gap:8px;align-items:center;">
        <input type="text" readonly value="${esc(res.key)}" class="mono" id="revealedKeyInput" style="flex:1;min-width:0;" />
        <button class="btn btn-sm btn-primary" onclick="copyRevealedKey()">复制</button>
      </div>`;
    document.getElementById("newMcpKeyName").value = "";
    document.getElementById("newMcpKeyDays").value = "";
    renderMcpSnippets();
    await loadMcpKeys();
    toast("个人 MCP Key 创建成功", "success");
  } catch (err) {
    toast(`创建失败: ${err.message}`, "error");
  }
}

function copyRevealedKey() {
  const inp = document.getElementById("revealedKeyInput");
  if (!inp) return;
  navigator.clipboard.writeText(inp.value).then(() => toast("已复制到剪贴板", "success"));
}

async function deleteMcpKey(id, name) {
  if (!(await confirmAction({ title: "确认吊销 MCP Key", message: `确定吊销 MCP Key「${name}」吗？使用该 Key 的 AI 工具将立即失效。`, confirmText: "确认吊销", danger: true }))) return;
  try {
    await api(`/api/mcp-keys/${id}/delete`, { method: "POST" });
    toast("MCP Key 已吊销", "success");
    await loadMcpKeys();
  } catch (err) {
    toast(`吊销失败: ${err.message}`, "error");
  }
}

/* ---------------- Audit Logs (Scrollable Table + Auto Lazy Load) ---------------- */
function renderAuditRowHtml(l) {
  const srcBadge =
    l.source === "mcp"
      ? `<span class="badge badge-purple">MCP</span> ${l.mcp_key_name ? `<span class="mono" style="font-size:11px;color:var(--text-muted);">${esc(l.mcp_key_name)}</span>` : ""}`
      : l.source === "web"
      ? `<span class="badge badge-cyan">Web</span>`
      : `<span class="badge badge-stopped">System</span>`;
  return `
    <tr>
      <td class="mono">${esc(fmtTime(l.ts))}</td>
      <td style="font-weight:600;">${esc(l.display_name || l.username)}</td>
      <td>${srcBadge}</td>
      <td class="mono" style="color:#93c5fd;">${esc(l.action)}</td>
      <td>${esc(l.target_type)} ${l.target_name ? `<strong>${esc(l.target_name)}</strong>` : ""} ${l.target_id ? `<span class="mono" style="color:var(--text-muted);">#${esc(l.target_id)}</span>` : ""}</td>
      <td><span class="mono truncate" data-full="${esc(l.detail || "")}">${esc(l.detail || "-")}</span></td>
      <td class="mono" style="color:var(--text-muted);">${esc(l.ip_address || "-")}</td>
    </tr>`;
}

function syncAuditUserFilter() {
  const wrap = document.getElementById("ssAuditUser");
  if (wrap) {
    const isAdmin = !!(state.user && state.user.role === "admin");
    wrap.style.display = isAdmin ? "inline-block" : "none";
    if (!isAdmin) state.auditUserFilters = [];
    if (isAdmin && (!state.users || !state.users.length) && !state._loadingUsers) {
      state._loadingUsers = true;
      api("/api/users").then((u) => { state.users = u || []; syncAuditUserFilter(); syncTaskServerFilterOptions(); }).catch(() => {}).finally(() => { state._loadingUsers = false; });
    }
    const userMap = new Map();
    (state.users || []).forEach((u) => userMap.set(u.username, u.display_name || u.username));
    (state.auditLogs || []).forEach((l) => {
      if (l.username && !userMap.has(l.username)) userMap.set(l.username, l.display_name || l.username);
    });
    const opts = Array.from(userMap.entries())
      .sort((a, b) => a[1].localeCompare(b[1]))
      .map(([uname, dname]) => ({ value: uname, label: dname, sub: dname !== uname ? uname : "" }));
    renderSearchSelect("ssAuditUser", {
      multiple: true,
      placeholder: "全部操作人",
      options: opts,
      values: state.auditUserFilters || [],
      onChange: (vals) => {
        state.auditUserFilters = vals || [];
        loadAuditLogs();
      },
    });
  }
  const srcWrap = document.getElementById("ssAuditSource");
  if (srcWrap) {
    renderSearchSelect("ssAuditSource", {
      multiple: true,
      placeholder: "全部来源",
      options: [
        { value: "web", label: "Web 控制台" },
        { value: "mcp", label: "MCP 调用" },
        { value: "system", label: "系统" },
      ],
      values: state.auditSourceFilters || [],
      onChange: (vals) => {
        state.auditSourceFilters = vals || [];
        loadAuditLogs();
      },
    });
  }
}

async function loadAuditLogs(silent = false, append = false) {
  if (state.auditLoading) return;
  if (append && !state.auditHasMore) return;
  syncAuditUserFilter();

  const pageSize = 40;
  if (!append) {
    state.auditOffset = 0;
    state.auditHasMore = true;
  }

  const params = new URLSearchParams();
  const u = (state.auditUserFilters || []).join(",");
  const s = (state.auditSourceFilters || []).join(",");
  const a = document.getElementById("auditFilterAction").value.trim();
  if (u) params.set("username", u);
  if (s) params.set("source", s);
  if (a) params.set("action", a);
  params.set("limit", String(pageSize));
  params.set("offset", String(state.auditOffset));

  state.auditLoading = true;
  const footer = document.getElementById("auditLazyFooter");
  if (footer && append) footer.textContent = "加载更多日志...";

  try {
    const rows = await api(`/api/audit-logs?${params.toString()}`);
    if (!append) {
      state.auditLogs = rows;
    } else {
      state.auditLogs = state.auditLogs.concat(rows);
    }
    state.auditOffset = state.auditLogs.length;
    state.auditHasMore = rows.length >= pageSize;

    const tbody = document.getElementById("auditTableBody");
    if (!state.auditLogs.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无操作日志</td></tr>`;
      if (footer) footer.textContent = "";
    } else {
      tbody.innerHTML = state.auditLogs.map(renderAuditRowHtml).join("");
      if (footer) {
        footer.textContent = state.auditHasMore ? "向下滑动自动加载更多..." : `已加载全部 ${state.auditLogs.length} 条记录`;
      }
    }
  } catch (err) {
    if (!silent) toast(`加载操作日志失败: ${err.message}`, "error");
  } finally {
    state.auditLoading = false;
  }
}

document.getElementById("auditScrollBox").addEventListener("scroll", (e) => {
  const el = e.target;
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 60) {
    loadAuditLogs(true, true);
  }
});

/* ---------------- Users (Admin) ---------------- */
/* ---------------- Reusable Searchable Single/Multi Select ---------------- */
const _ssRegistry = {};

document.addEventListener("click", (e) => {
  if (!e.target.closest(".ss-wrap")) {
    document.querySelectorAll(".ss-wrap.open").forEach((el) => el.classList.remove("open"));
  }
});

function renderSearchSelect(containerId, cfg) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  const multiple = !!cfg.multiple;
  const options = cfg.options || [];
  const placeholder = cfg.placeholder || "请选择...";
  const prev = _ssRegistry[containerId];
  const query = prev && wrap.classList.contains("open") ? prev.query || "" : "";
  const selected = multiple
    ? new Set((cfg.values || []).map(String))
    : String(cfg.value ?? "");

  _ssRegistry[containerId] = { ...cfg, multiple, options, placeholder, selected, query };

  const caretSvg = `<svg class="ss-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
  let triggerInner = "";
  if (multiple) {
    const selOpts = options.filter((o) => selected.has(String(o.value)));
    if (!selOpts.length) {
      triggerInner = `<span style="color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;">${esc(placeholder)}</span>`;
    } else if (!wrap.classList.contains("ss-full")) {
      const tip = selOpts.map((o) => o.label).join("、");
      const text = selOpts.length === 1 ? selOpts[0].label : `${selOpts[0].label} +${selOpts.length - 1}`;
      triggerInner = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" data-tip="${esc(tip)}">${esc(text)}</span>`;
    } else {
      triggerInner = selOpts
        .map((o) => `<span class="ss-chip">${esc(o.label)}<span class="ss-chip-x" onclick="event.stopPropagation();ssToggleOpt('${containerId}','${esc(String(o.value))}')">&times;</span></span>`)
        .join("");
    }
  } else {
    const found = options.find((o) => String(o.value) === selected);
    const displayLabel = found ? found.label : (cfg.allowCustom && selected ? selected : placeholder);
    const isPlaceholder = !found && !(cfg.allowCustom && selected);
    triggerInner = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;${isPlaceholder ? "color:var(--text-muted);" : ""}">${esc(displayLabel)}</span>`;
  }

  const q = query.trim().toLowerCase();
  const filtered = q ? options.filter((o) => String(o.label).toLowerCase().includes(q) || String(o.sub || "").toLowerCase().includes(q)) : options;
  const rawQuery = query.trim();
  const hasExact = rawQuery && options.some((o) => String(o.value).toLowerCase() === q);
  let listItems = filtered
    .map((o) => {
      const valStr = String(o.value);
      const isSel = multiple ? selected.has(valStr) : selected === valStr;
      return `<div class="ss-opt ${isSel ? "selected" : ""}" onclick="event.stopPropagation();ssToggleOpt('${containerId}','${esc(valStr)}')">
        <span>${esc(o.label)}${o.sub ? ` <span style="color:var(--text-muted);font-size:11px;">${esc(o.sub)}</span>` : ""}</span>
        ${isSel ? `<span>✓</span>` : ""}
      </div>`;
    });
  if (cfg.allowCustom && !multiple && rawQuery && !hasExact) {
    listItems.unshift(
      `<div class="ss-opt" onclick="event.stopPropagation();ssToggleOpt('${containerId}','${esc(rawQuery)}')">
        <span>使用「${esc(rawQuery)}」</span>
      </div>`
    );
  }
  const listHtml = listItems.length
    ? listItems.join("")
    : `<div class="ss-empty">${cfg.emptyText || "无匹配项"}</div>`;

  const wasOpen = wrap.classList.contains("open");
  const prevList = wasOpen ? wrap.querySelector(".ss-list") : null;
  const prevScrollTop = prevList ? prevList.scrollTop : 0;
  wrap.innerHTML = `
    <button type="button" class="ss-trigger" onclick="event.stopPropagation();ssToggleOpen('${containerId}')">
      ${triggerInner}${caretSvg}
    </button>
    <div class="ss-dropdown" onclick="event.stopPropagation()">
      <input type="text" class="ss-search" placeholder="搜索..." value="${esc(query)}" oninput="ssFilter('${containerId}', this.value)" />
      <div class="ss-list">${listHtml}</div>
    </div>`;
  if (wasOpen) {
    wrap.classList.add("open");
    ssPositionDropdown(wrap);
    const newList = wrap.querySelector(".ss-list");
    if (newList && prevScrollTop > 0) newList.scrollTop = prevScrollTop;
    const inp = wrap.querySelector(".ss-search");
    if (inp) {
      inp.focus();
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
  }
}

function ssPositionDropdown(wrap) {
  if (!wrap) return;
  const trigger = wrap.querySelector(".ss-trigger");
  const dd = wrap.querySelector(".ss-dropdown");
  if (!trigger || !dd) return;
  const r = trigger.getBoundingClientRect();
  const ddW = Math.max(r.width, 195);
  const left = Math.min(r.left, Math.max(8, window.innerWidth - ddW - 8));
  dd.style.width = `${ddW}px`;
  dd.style.left = `${left}px`;
  const spaceBelow = window.innerHeight - r.bottom;
  if (spaceBelow < 230 && r.top > 230) {
    dd.style.top = "auto";
    dd.style.bottom = `${window.innerHeight - r.top + 4}px`;
  } else {
    dd.style.bottom = "auto";
    dd.style.top = `${r.bottom + 4}px`;
  }
}

function ssToggleOpen(containerId) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  const opening = !wrap.classList.contains("open");
  document.querySelectorAll(".ss-wrap.open").forEach((el) => el.classList.remove("open"));
  if (opening) {
    wrap.classList.add("open");
    ssPositionDropdown(wrap);
    const inp = wrap.querySelector(".ss-search");
    if (inp) inp.focus();
  }
}

function ssFilter(containerId, q) {
  const reg = _ssRegistry[containerId];
  if (!reg) return;
  reg.query = q;
  renderSearchSelect(containerId, {
    ...reg,
    values: reg.multiple ? Array.from(reg.selected) : undefined,
    value: reg.multiple ? undefined : reg.selected,
  });
}

function ssToggleOpt(containerId, valStr) {
  const reg = _ssRegistry[containerId];
  if (!reg) return;
  if (reg.multiple) {
    if (reg.selected.has(valStr)) reg.selected.delete(valStr);
    else reg.selected.add(valStr);
    const vals = Array.from(reg.selected);
    renderSearchSelect(containerId, { ...reg, values: vals });
    if (reg.onChange) reg.onChange(vals);
  } else {
    reg.selected = valStr;
    reg.query = "";
    const wrap = document.getElementById(containerId);
    if (wrap) wrap.classList.remove("open");
    renderSearchSelect(containerId, { ...reg, value: valStr });
    if (reg.onChange) reg.onChange(valStr);
  }
}

function ssGetValues(containerId) {
  const reg = _ssRegistry[containerId];
  if (!reg) return [];
  return reg.multiple ? Array.from(reg.selected) : [reg.selected];
}

async function openUserModal(userId = null) {
  if (!state.resourceGroups) await loadResourceGroups();
  document.getElementById("userForm").reset();
  document.getElementById("editUserId").value = userId || "";
  const nameInp = document.getElementById("newUserName");
  const pwInp = document.getElementById("newUserPass");
  const pwHint = document.getElementById("newUserPwHint");
  let userGids = [];
  if (userId) {
    const u = (state.users || []).find((x) => x.id === userId);
    if (!u) return;
    document.getElementById("userModalTitle").textContent = `编辑用户 - ${u.username}`;
    nameInp.value = u.username;
    nameInp.disabled = true;
    nameInp.required = false;
    document.getElementById("newUserDisplay").value = u.display_name || "";
    document.getElementById("newUserEmail").value = u.email || "";
    document.getElementById("newUserRole").value = u.role || "member";
    pwInp.required = false;
    pwHint.textContent = "(留空不修改)";
    userGids = (u.group_ids || []).map(String);
  } else {
    document.getElementById("userModalTitle").textContent = "新增用户";
    nameInp.disabled = false;
    nameInp.required = true;
    pwInp.required = true;
    pwHint.textContent = "*";
  }
  renderSearchSelect("userGroupsSelect", {
    multiple: true,
    placeholder: "搜索并选择所属资源组...",
    options: (state.resourceGroups || []).map((g) => ({ value: String(g.id), label: g.name })),
    values: userGids,
  });
  openModal("userModal");
}

function renderUsersTable() {
  const tbody = document.getElementById("usersTableBody");
  if (!tbody) return;
  const q = ((document.getElementById("userSearchInput") && document.getElementById("userSearchInput").value) || "").trim().toLowerCase();
  const list = (state.users || []).filter((u) => {
    if (!q) return true;
    return (
      String(u.username || "").toLowerCase().includes(q) ||
      String(u.display_name || "").toLowerCase().includes(q) ||
      String(u.email || "").toLowerCase().includes(q)
    );
  });
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无匹配的用户</td></tr>`;
    return;
  }
  tbody.innerHTML = list
    .map((u) => {
      const isSelf = !!(state.user && state.user.id === u.id);
      return `
    <tr>
      <td><strong>#${u.id} ${esc(u.username)}</strong>${isSelf ? ` <span class="badge badge-cyan" style="min-width:44px;margin-left:4px;">当前</span>` : ""}</td>
      <td>${esc(u.display_name)}</td>
      <td class="mono" style="font-size:12px;color:var(--text-muted);">${esc(u.email || "-")}</td>
      <td style="font-size:12.5px;color:${u.role === "admin" ? "#c4b5fd" : "var(--text-muted)"};">${u.role === "admin" ? "管理员" : "普通成员"}</td>
      <td>${u.is_active ? `<span class="badge badge-online">正常</span>` : `<span class="badge badge-offline">已禁用</span>`}</td>
      <td class="mono">${esc(fmtTime(u.last_login_at))}</td>
      <td>
        <div class="action-row">
          <button class="btn btn-xs btn-uniform" onclick="openUserModal(${u.id})">编辑</button>
          ${isSelf ? "" : `<button class="btn btn-xs btn-uniform" onclick="toggleUserActive(${u.id}, ${!u.is_active})">${u.is_active ? "禁用" : "启用"}</button>`}
          ${isSelf ? "" : `<button class="btn btn-xs btn-uniform" onclick="toggleUserRole(${u.id}, '${u.role === "admin" ? "member" : "admin"}')">${u.role === "admin" ? "设为成员" : "设为管理员"}</button>`}
          ${isSelf ? "" : `<button class="btn btn-xs btn-uniform btn-danger" onclick="deleteUser(${u.id}, '${esc(u.username)}')">删除</button>`}
        </div>
      </td>
    </tr>`;
    })
    .join("");
}

async function loadUsers() {
  try {
    state.users = await api("/api/users");
    renderUsersTable();
    loadResourceGroups();
    loadSmtpSettings();
  } catch (err) {
    toast(`加载用户失败: ${err.message}`, "error");
  }
}

async function submitCreateUser(e) {
  e.preventDefault();
  const editId = document.getElementById("editUserId").value;
  const groupIds = ssGetValues("userGroupsSelect").map(Number).filter(Boolean);
  try {
    if (editId) {
      const payload = {
        display_name: document.getElementById("newUserDisplay").value.trim(),
        email: document.getElementById("newUserEmail").value.trim(),
        role: document.getElementById("newUserRole").value,
        group_ids: groupIds,
      };
      const pw = document.getElementById("newUserPass").value;
      if (pw) payload.password = pw;
      await api(`/api/users/${editId}/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("用户信息已更新", "success");
    } else {
      await api("/api/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("newUserName").value.trim(),
          display_name: document.getElementById("newUserDisplay").value.trim(),
          email: document.getElementById("newUserEmail").value.trim(),
          password: document.getElementById("newUserPass").value,
          role: document.getElementById("newUserRole").value,
          group_ids: groupIds,
        }),
      });
      toast("用户创建成功", "success");
    }
    document.getElementById("userForm").reset();
    closeModal("userModal");
    await loadUsers();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

/* ---------------- Resource Groups (Dedicated Card Page) & SMTP ---------------- */
async function loadResourceGroups() {
  try {
    const res = await api("/api/resource-groups");
    state.resourceGroups = res.groups || [];
    renderResourceGroupsGrid();
    syncDashboardScopeOptions();
  } catch {}
}

function renderResourceGroupsGrid() {
  const grid = document.getElementById("resourceGroupsGrid");
  const addBtn = document.getElementById("groupsAddBtn");
  const isAdmin = !!(state.user && state.user.role === "admin");
  if (addBtn) addBtn.style.display = isAdmin ? "inline-flex" : "none";
  if (!grid) return;
  const groups = (state.resourceGroups || []).filter((g) => {
    const q = ((document.getElementById("rgSearchInput") && document.getElementById("rgSearchInput").value) || "").trim().toLowerCase();
    if (!q) return true;
    const srvMapTmp = Object.fromEntries((state.servers || []).map((s) => [s.id, s.name]));
    const colabMapTmp = Object.fromEntries((state.colabAccounts || []).map((a) => [a.id, a.email]));
    const hay = [
      g.name,
      g.description || "",
      ...(g.members || []).map((m) => `${m.display_name || ""} ${m.username || ""}`),
      ...(g.server_ids || []).map((id) => srvMapTmp[id] || ""),
      ...(g.colab_account_ids || []).map((id) => colabMapTmp[id] || ""),
    ].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if ((!state.colabAccounts || !state.colabAccounts.length) && !state._loadingColabs) {
    state._loadingColabs = true;
    loadColabAccounts().then(() => renderResourceGroupsGrid()).finally(() => { state._loadingColabs = false; });
  }
  if (!groups.length) {
    grid.innerHTML = `<div class="card empty-state" style="grid-column:1/-1;">${isAdmin ? "暂无资源组，点击右上角「+ 新建资源组」创建" : "您暂未被分配到任何资源组"}</div>`;
    return;
  }
  const srvMap = Object.fromEntries((state.servers || []).map((s) => [s.id, s]));
  const colabMap = Object.fromEntries((state.colabAccounts || []).map((a) => [a.id, a]));
  const renderLimitedPills = (items, emptyText, renderOne, renderTipItem, maxShow = 3) => {
    if (!items.length) return `<span style="color:var(--text-muted);font-size:12px;">${emptyText}</span>`;
    const shown = items.slice(0, maxShow).map(renderOne).join("");
    if (items.length <= maxShow) return shown;
    const tipHtml = `<div class="tip-vlist">${items.map(renderTipItem).join("")}</div>`;
    return `${shown}<span class="rg-pill rg-pill-more" data-tip-html="${esc(tipHtml)}">+${items.length - maxShow} ...</span>`;
  };
  grid.innerHTML = groups
    .map((g) => {
      const membersHtml = renderLimitedPills(
        g.members || [],
        "暂无成员",
        (m) => `<span class="rg-pill" data-tip="${esc(m.display_name || m.username)}">${esc(m.display_name || m.username)}</span>`,
        (m) => `<div class="tip-vitem"><span>${esc(m.display_name || m.username)}</span></div>`,
        4
      );
      const srvsHtml = renderLimitedPills(
        g.server_ids || [],
        "暂无客机",
        (id) => {
          const s = srvMap[id];
          const on = s && s.status === "online";
          const name = s ? s.name : `#${id}`;
          return `<span class="rg-pill" data-tip="${esc(name)} (${on ? "在线" : "离线"})"><span class="rg-dot ${on ? "on" : ""}"></span>${esc(name)}</span>`;
        },
        (id) => {
          const s = srvMap[id];
          const on = s && s.status === "online";
          const name = s ? s.name : `#${id}`;
          return `<div class="tip-vitem"><span class="rg-dot ${on ? "on" : ""}"></span><span style="color:${on ? "#e2e8f0" : "#94a3b8"};">${esc(name)}</span><span style="margin-left:auto;font-size:11px;color:${on ? "#34d399" : "#94a3b8"};">${on ? "在线" : "离线"}</span></div>`;
        },
        4
      );
      const colabsHtml = renderLimitedPills(
        g.colab_account_ids || [],
        "暂无 Colab",
        (id) => {
          const a = colabMap[id];
          const full = a ? a.email : `Colab #${id}`;
          const shortName = full.includes("@") ? full.split("@")[0] : full;
          return `<span class="rg-pill" data-tip="${esc(full)}">${esc(shortName)}</span>`;
        },
        (id) => {
          const a = colabMap[id];
          const full = a ? a.email : `Colab #${id}`;
          return `<div class="tip-vitem"><span>${esc(full)}</span></div>`;
        },
        3
      );
      return `
      <div class="rg-card">
        <div class="rg-card-head">
          <div>
            <div class="rg-card-title">${esc(g.name)}</div>
            ${g.description ? `<div class="rg-card-desc">${esc(g.description)}</div>` : ""}
          </div>
          ${isAdmin ? `<div class="action-row"><button type="button" class="btn btn-xs" onclick="openResourceGroupModal(${g.id})">编辑</button><button type="button" class="btn btn-xs btn-danger" onclick="deleteResourceGroup(${g.id}, '${esc(g.name)}')">删除</button></div>` : ""}
        </div>
        <div>
          <div class="rg-sec-label">成员 (${(g.members || []).length})</div>
          <div class="rg-pill-list">${membersHtml}</div>
        </div>
        <div>
          <div class="rg-sec-label">客机设备 (${(g.server_ids || []).length})</div>
          <div class="rg-pill-list">${srvsHtml}</div>
        </div>
        <div>
          <div class="rg-sec-label">Colab 账号 (${(g.colab_account_ids || []).length})</div>
          <div class="rg-pill-list">${colabsHtml}</div>
        </div>
      </div>`;
    })
    .join("");
}

async function openResourceGroupModal(groupId = null) {
  if (!state.users || !state.users.length) state.users = await api("/api/users").catch(() => []);
  if (!state.colabAccounts || !state.colabAccounts.length) await loadColabAccounts();
  document.getElementById("resourceGroupForm").reset();
  document.getElementById("rgId").value = groupId || "";
  const g = groupId ? (state.resourceGroups || []).find((x) => x.id === groupId) : null;
  document.getElementById("rgModalTitle").textContent = g ? `编辑资源组 - ${g.name}` : "新建资源组";
  document.getElementById("rgName").value = g ? g.name : "";
  document.getElementById("rgDesc").value = g ? g.description || "" : "";

  renderSearchSelect("rgMembersSelect", {
    multiple: true,
    placeholder: "搜索并选择成员用户...",
    options: (state.users || []).map((u) => ({
      value: String(u.id),
      label: u.display_name || u.username,
      sub: u.display_name && u.display_name !== u.username ? u.username : "",
    })),
    values: ((g && g.member_ids) || []).map(String),
  });
  renderSearchSelect("rgServersSelect", {
    multiple: true,
    placeholder: "搜索并选择客机节点...",
    options: (state.servers || []).filter((s) => (s.provider || "ssh") !== "colab").map((s) => ({ value: String(s.id), label: s.name, sub: s.host })),
    values: ((g && g.server_ids) || []).map(String),
  });
  renderSearchSelect("rgColabSelect", {
    multiple: true,
    placeholder: "搜索并选择 Colab 账号...",
    options: (state.colabAccounts || []).map((a) => ({ value: String(a.id), label: a.email, sub: `${Number(a.current_balance || 0).toFixed(1)} CU` })),
    values: ((g && g.colab_account_ids) || []).map(String),
  });
  openModal("resourceGroupModal");
}

async function submitResourceGroupForm(e) {
  e.preventDefault();
  const gid = document.getElementById("rgId").value;
  const payload = {
    name: document.getElementById("rgName").value.trim(),
    description: document.getElementById("rgDesc").value.trim(),
    member_ids: ssGetValues("rgMembersSelect").map(Number).filter(Boolean),
    server_ids: ssGetValues("rgServersSelect").map(Number).filter(Boolean),
    colab_account_ids: ssGetValues("rgColabSelect").map(Number).filter(Boolean),
  };
  try {
    if (gid) {
      await api(`/api/resource-groups/${gid}/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("资源组已更新", "success");
    } else {
      await api("/api/resource-groups", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("资源组已创建", "success");
    }
    closeModal("resourceGroupModal");
    await loadResourceGroups();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

async function deleteResourceGroup(gid, name) {
  const ok = await confirmAction(`确定删除资源组「${name}」吗？`, "删除资源组", "删除");
  if (!ok) return;
  try {
    await api(`/api/resource-groups/${gid}/delete`, { method: "POST" });
    toast("资源组已删除", "success");
    await loadResourceGroups();
  } catch (err) {
    toast(`删除失败: ${err.message}`, "error");
  }
}

async function loadSmtpSettings() {
  try {
    const res = await api("/api/settings/smtp");
    const c = res.smtp || {};
    document.getElementById("smtpHost").value = c.host || "";
    document.getElementById("smtpPort").value = c.port || 465;
    document.getElementById("smtpUser").value = c.username || "";
    document.getElementById("smtpPass").value = "";
    document.getElementById("smtpFrom").value = c.from_email || "";
    const fnEl = document.getElementById("smtpFromName");
    if (fnEl) fnEl.value = c.from_name || "ClusterPilot";
    document.getElementById("smtpSsl").checked = c.use_ssl !== false;
    document.getElementById("smtpTls").checked = !!c.use_tls;
    const sum = document.getElementById("smtpStatusSummary");
    if (sum) sum.textContent = c.host ? `已配置 · ${c.host}` : "未配置";
  } catch {}
}

async function saveSmtpSettings(e) {
  e.preventDefault();
  const hostVal = document.getElementById("smtpHost").value.trim();
  const payload = {
    enabled: !!hostVal,
    host: hostVal,
    port: Number(document.getElementById("smtpPort").value || 465),
    username: document.getElementById("smtpUser").value.trim(),
    from_email: document.getElementById("smtpFrom").value.trim(),
    from_name: (document.getElementById("smtpFromName") ? document.getElementById("smtpFromName").value.trim() : ""),
    use_ssl: document.getElementById("smtpSsl").checked,
    use_tls: document.getElementById("smtpTls").checked,
  };
  const pw = document.getElementById("smtpPass").value;
  if (pw) payload.password = pw;
  try {
    await api("/api/settings/smtp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    toast("SMTP 邮件配置已保存", "success");
    await loadSmtpSettings();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

async function testSmtpSettings() {
  try {
    toast("正在发送测试邮件...");
    const res = await api("/api/settings/smtp/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    toast(res.message || "测试邮件已发送", "success");
  } catch (err) {
    toast(`发送失败: ${err.message}`, "error");
  }
}

async function toggleUserActive(id, active) {
  try {
    await api(`/api/users/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ is_active: active }),
    });
    toast(active ? "用户已启用" : "用户已禁用", "success");
    await loadUsers();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function toggleUserRole(id, role) {
  try {
    await api(`/api/users/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role }),
    });
    toast("角色已更新", "success");
    await loadUsers();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function resetUserPassword(id, username) {
  const pw = prompt(`为用户「${username}」设置新密码（至少 4 位）：`);
  if (!pw || pw.length < 4) return;
  try {
    await api(`/api/users/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pw }),
    });
    toast("密码已重置", "success");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function deleteUser(id, username) {
  if (!(await confirmAction({ title: "确认删除用户", message: `确定删除用户「${username}」吗？其个人 MCP Key 也会一并失效。`, confirmText: "确认删除", danger: true }))) return;
  try {
    await api(`/api/users/${id}/delete`, { method: "POST" });
    toast("用户已删除", "success");
    await loadUsers();
  } catch (err) {
    toast(err.message, "error");
  }
}

function envBadgeHtml(srv) {
  if (srv.status !== "online") {
    return `<span class="badge badge-stopped">未知</span>`;
  }
  const st = srv.env_status || "pending";
  const msg = srv.env_message || "";
  const clickAttr = `onclick="viewBootstrapLogs(${srv.id}, '${esc(srv.name)}', event)"`;
  if (st === "ready") {
    return `<span class="badge badge-online badge-clickable" ${clickAttr} data-tip="${esc(msg || "环境已就绪（点击查看配置日志）")}">已就绪</span>`;
  }
  if (st === "checking") {
    return `<span class="badge badge-paused badge-clickable" ${clickAttr} data-tip="${esc(msg || "正在自动检测并配置环境（点击查看实时安装日志）")}">配置中</span>`;
  }
  if (st === "failed") {
    return `<span class="badge badge-failed badge-clickable" ${clickAttr} data-tip="${esc(msg || "环境配置失败（点击查看安装日志）")}">环境异常</span>`;
  }
  return `<span class="badge badge-stopped badge-clickable" ${clickAttr} data-tip="待自检（点击查看日志）">待自检</span>`;
}

async function viewBootstrapLogs(serverId, name, ev) {
  if (ev) ev.stopPropagation();
  if (state.bootstrapLogTimer) {
    clearInterval(state.bootstrapLogTimer);
    state.bootstrapLogTimer = null;
  }
  document.getElementById("logModalTitle").textContent = `环境配置日志 - ${name}`;
  document.getElementById("logModalMeta").innerHTML = `<div style="font-size:12px;color:var(--text-muted);">正在拉取远程安装日志...</div>`;
  document.getElementById("logModalContent").textContent = "加载中...";
  state.logLivePaused = false;
  setLogLiveIndicator(true, true);
  openModal("logModal");

  const pull = async () => {
    try {
      const res = await api(`/api/servers/${serverId}/bootstrap/logs?lines=200`);
      const isChecking = res.env_status === "checking";
      const statusText = isChecking ? "配置中" : res.env_status === "ready" ? "已就绪" : res.env_status;
      document.getElementById("logModalMeta").innerHTML =
        `<div style="font-size:12px;display:flex;gap:12px;flex-wrap:wrap;"><span>状态: <strong>${esc(statusText)}</strong></span><span>${esc(res.env_message || "")}</span></div>`;
      const box = document.getElementById("logModalContent");
      box.textContent = res.logs || "(暂无环境安装日志)";
      box.scrollTop = box.scrollHeight;
      setLogLiveIndicator(isChecking, !state.logLivePaused);
      if (!isChecking && state.bootstrapLogTimer) {
        clearInterval(state.bootstrapLogTimer);
        state.bootstrapLogTimer = null;
      }
    } catch (err) {
      document.getElementById("logModalContent").textContent = `获取失败: ${err.message}`;
    }
  };
  state.logLivePullFn = pull;
  await pull();
  state.bootstrapLogTimer = setInterval(() => {
    if (document.getElementById("logModal").classList.contains("open")) {
      if (!state.logLivePaused) pull();
    } else if (state.bootstrapLogTimer) {
      clearInterval(state.bootstrapLogTimer);
      state.bootstrapLogTimer = null;
    }
  }, 3000);
}

function setDashboardScopeFilter(val) {
  state.dashboardScopeFilter = val || "all";
  renderDashboard();
}

function filterResourcesByScopes(items, scopes, kind) {
  if (!scopes || !scopes.length) return items || [];
  const uid = state.user ? state.user.id : null;
  const grpServerIds = new Set();
  const grpColabIds = new Set();
  scopes.forEach((sc) => {
    if (sc.startsWith("group:")) {
      const gid = Number(sc.slice(6));
      const grp = (state.resourceGroups || []).find((g) => g.id === gid);
      if (grp) {
        (grp.server_ids || []).forEach((id) => grpServerIds.add(id));
        (grp.colab_account_ids || []).forEach((id) => grpColabIds.add(id));
      }
    }
  });
  const wantMine = scopes.includes("mine");
  return (items || []).filter((x) => {
    if (kind === "server") {
      return (wantMine && uid && x.owner_user_id === uid) || grpServerIds.has(x.id);
    }
    if (kind === "colab") {
      return (wantMine && uid && x.owner_user_id === uid) || grpColabIds.has(x.id);
    }
    if (kind === "task") {
      return (wantMine && uid && x.created_by_user_id === uid) || grpServerIds.has(x.assigned_server_id) || grpServerIds.has(x.server_id);
    }
    return true;
  });
}

function syncDashboardScopeOptions() {
  const groups = (state.resourceGroups || []).filter((g) => {
    const q = ((document.getElementById("rgSearchInput") && document.getElementById("rgSearchInput").value) || "").trim().toLowerCase();
    if (!q) return true;
    const srvMapTmp = Object.fromEntries((state.servers || []).map((s) => [s.id, s.name]));
    const colabMapTmp = Object.fromEntries((state.colabAccounts || []).map((a) => [a.id, a.email]));
    const hay = [
      g.name,
      g.description || "",
      ...(g.members || []).map((m) => `${m.display_name || ""} ${m.username || ""}`),
      ...(g.server_ids || []).map((id) => srvMapTmp[id] || ""),
      ...(g.colab_account_ids || []).map((id) => colabMapTmp[id] || ""),
    ].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if ((!state.colabAccounts || !state.colabAccounts.length) && !state._loadingColabs) {
    state._loadingColabs = true;
    loadColabAccounts().then(() => renderResourceGroupsGrid()).finally(() => { state._loadingColabs = false; });
  }
  const opts = [
    { value: "mine", label: "仅我的资源" },
    ...groups.map((g) => ({ value: `group:${g.id}`, label: `资源组: ${g.name}` })),
  ];
  renderSearchSelect("ssDashboardScope", {
    multiple: true,
    placeholder: "全部可见资源",
    options: opts,
    values: state.dashboardScopes || [],
    onChange: (vals) => {
      state.dashboardScopes = vals || [];
      renderDashboard();
    },
  });
  renderSearchSelect("ssServersScope", {
    multiple: true,
    placeholder: "全部可见算力",
    options: opts,
    values: state.serversScopes || [],
    onChange: (vals) => {
      state.serversScopes = vals || [];
      renderServersTable();
      renderColabModalContent();
    },
  });
}

function setDashboardProviderFilter(mode) {
  state.dashboardProviderFilter = mode || "all";
  document.querySelectorAll("#dashboardProviderFilter .chip").forEach((b) => {
    b.classList.toggle("active", b.dataset.provider === state.dashboardProviderFilter);
  });
  renderDashboard();
}

/* ---------------- Render Dashboard ---------------- */
function renderDashboard() {
  const s = state.summary;
  if (!s) return;
  const scopes = state.dashboardScopes || [];
  const hasScope = scopes.length > 0;
  const scopedServers = hasScope ? filterResourcesByScopes(state.servers, scopes, "server") : (state.servers || []);
  const scopedColabs = hasScope ? filterResourcesByScopes(state.colabAccounts, scopes, "colab") : (state.colabAccounts || []);
  const scopedTasks = hasScope ? filterResourcesByScopes(state.tasks, scopes, "task") : (state.tasks || []);

  const serversTotal = scopedServers.length;
  const serversOnline = scopedServers.filter((x) => x.status === "online").length;
  const serversOffline = serversTotal - serversOnline;
  const expSoon = scopedServers.filter((x) => x.is_expiring_soon).length;

  const running = !hasScope ? ((s.tasks_by_status && s.tasks_by_status.running) || 0) : scopedTasks.filter((t) => t.status === "running").length;
  const queued = !hasScope ? ((s.tasks_by_status && s.tasks_by_status.queued) || 0) : scopedTasks.filter((t) => t.status === "queued").length;
  const paused = !hasScope ? ((s.tasks_by_status && s.tasks_by_status.paused) || 0) : scopedTasks.filter((t) => t.status === "paused").length;

  const onlineServers = scopedServers.filter((x) => x.status === "online");
  let totalVramMb = 0;
  let usedVramMb = 0;
  let gpuUtilSum = 0;
  let gpuCntLive = 0;
  let gpusTotal = 0;
  let gpusAllocated = 0;
  for (const srv of onlineServers) {
    const gpus = (srv.last_metrics && srv.last_metrics.gpus) || [];
    gpusTotal += gpus.length;
    const rawAlloc = srv.allocated_gpus;
    const allocCount = Array.isArray(rawAlloc)
      ? rawAlloc.length
      : typeof rawAlloc === "string"
        ? rawAlloc.split(",").filter((x) => x.trim() !== "").length
        : Number.isFinite(Number(rawAlloc))
          ? Number(rawAlloc)
          : 0;
    gpusAllocated += allocCount;
    for (const g of gpus) {
      totalVramMb += Number(g.mem_total_mb || 0);
      usedVramMb += Number(g.mem_used_mb || 0);
      gpuUtilSum += Number(g.util_percent || 0);
      gpuCntLive += 1;
    }
  }
  const gpusFree = Math.max(0, gpusTotal - gpusAllocated);
  const avgGpuUtil = gpuCntLive ? Math.round(gpuUtilSum / gpuCntLive) : 0;
  const totalVramGb = Math.round(totalVramMb / 1024);
  const usedVramGb = Math.round(usedVramMb / 1024);
  const onlinePct = serversTotal ? Math.round((serversOnline / serversTotal) * 100) : 0;
  const gpuAllocPct = gpusTotal ? Math.min(100, Math.round((gpusAllocated / gpusTotal) * 100)) : 0;
  const activeTotal = running + queued + paused;
  const taskRunPct = activeTotal ? Math.round((running / activeTotal) * 100) : 0;
  const colabAccCnt = !hasScope ? Number(s.colab_accounts_total || 0) : scopedColabs.length;
  const colabCu = !hasScope ? Number(s.colab_total_balance_cu || 0) : scopedColabs.reduce((acc, a) => acc + Number(a.current_balance || a.ccu_balance || 0), 0);
  const colabRate = !hasScope ? Number(s.colab_total_rate_hourly || 0) : scopedColabs.reduce((acc, a) => acc + Number(a.consumption_rate_hourly || a.ccu_rate_hourly || 0), 0);
  const colabInsts = !hasScope ? Number(s.colab_active_assignments || 0) : scopedColabs.reduce((acc, a) => acc + Number(a.assignments_count || a.active_assignments || 0), 0);

  document.getElementById("kpiGrid").innerHTML = `
    <div class="kpi-card" style="--kpi-accent:#34d399;">
      <div class="kpi-top">
        <span class="kpi-label">算力节点</span>
        <span class="kpi-pill ${serversOffline > 0 ? "warn" : "ok"}">${serversOffline > 0 ? `${serversOffline} 离线` : "全部在线"}</span>
      </div>
      <div class="kpi-main">
        <span class="kpi-value mono">${serversOnline}</span>
        <span class="kpi-unit">/ ${serversTotal} 台</span>
      </div>
      <div class="kpi-bar"><div class="kpi-bar-fill" style="width:${onlinePct}%;"></div></div>
      <div class="kpi-foot">
        <span>在线 ${serversOnline} · 离线 ${serversOffline}</span>
        <span style="${expSoon > 0 ? "color:#fbbf24;font-weight:600;" : ""}">即将到期 ${expSoon} 台</span>
      </div>
    </div>

    <div class="kpi-card" style="--kpi-accent:#38bdf8;">
      <div class="kpi-top">
        <span class="kpi-label">集群 GPU</span>
        <span class="kpi-pill info">算力 ${avgGpuUtil}%</span>
      </div>
      <div class="kpi-main">
        <span class="kpi-value mono">${gpusFree}</span>
        <span class="kpi-unit">空闲 / ${gpusTotal} 卡</span>
      </div>
      <div class="kpi-bar"><div class="kpi-bar-fill" style="width:${gpuAllocPct}%;"></div></div>
      <div class="kpi-foot">
        <span>已分配 ${gpusAllocated} 卡</span>
        <span class="mono">显存 ${usedVramGb}/${totalVramGb}G</span>
      </div>
    </div>

    <div class="kpi-card" style="--kpi-accent:#60a5fa;">
      <div class="kpi-top">
        <span class="kpi-label">训练任务</span>
        <span class="kpi-pill ${running > 0 ? "ok" : queued > 0 ? "warn" : ""}">${running > 0 ? "运行中" : queued > 0 ? `排队 ${queued}` : paused > 0 ? `暂停 ${paused}` : "空闲"}</span>
      </div>
      <div class="kpi-main">
        <span class="kpi-value mono">${running}</span>
        <span class="kpi-unit">运行中</span>
      </div>
      <div class="kpi-bar"><div class="kpi-bar-fill" style="width:${taskRunPct}%;"></div></div>
      <div class="kpi-foot">
        <span>排队中 ${queued}</span>
        <span>暂停中 ${paused}</span>
      </div>
    </div>

    <div class="kpi-card" style="--kpi-accent:#a78bfa;">
      <div class="kpi-top">
        <span class="kpi-label">Colab 算力</span>
        <span class="kpi-pill ${colabRate > 0 ? "warn" : "purple"}">${colabRate.toFixed(2)} /hr</span>
      </div>
      <div class="kpi-main">
        <span class="kpi-value mono">${colabCu.toFixed(1)}</span>
        <span class="kpi-unit">CU 剩余</span>
      </div>
      <div class="kpi-foot">
        <span>${colabAccCnt} 个账号</span>
        <span>活跃实例 ${colabInsts} 台</span>
      </div>
    </div>
  `;

  // Compact Active Tasks Cards above servers (hidden automatically when 0 active)
  const activeWrap = document.getElementById("dashboardActiveTasksWrap");
  const activeGrid = document.getElementById("dashboardActiveTasks");
  const activeCountEl = document.getElementById("dashboardActiveTasksCount");
  if (activeWrap && activeGrid) {
    const order = { running: 0, paused: 1, uploading: 2, queued: 3 };
    const activeTasks = (state.tasks || [])
      .filter((t) => t.status in order)
      .sort((a, b) => (order[a.status] - order[b.status]) || (b.id - a.id));

    if (!activeTasks.length) {
      activeWrap.style.display = "none";
      activeGrid.innerHTML = "";
    } else {
      activeWrap.style.display = "block";
      if (activeCountEl) {
        const parts = [];
        if (running) parts.push(`${running} 运行中`);
        if (paused) parts.push(`${paused} 暂停`);
        if (queued) parts.push(`${queued} 排队`);
        activeCountEl.textContent = parts.length ? `· ${parts.join(" · ")}` : "";
      }
      const nowSec = Date.now() / 1000;
      activeGrid.innerHTML = activeTasks
        .map((t) => {
          const ru = t.resource_usage || {};
          const etaHtml = t.status === "running" || t.status === "paused"
            ? (taskEtaBadgeHtml(t) || `<span class="mono" style="color:var(--text-muted);">${t.started_at ? fmtCompactDuration(Math.max(0, nowSec - t.started_at)) : "运行中"}</span>`)
            : `<span class="badge badge-${t.status}" style="height:20px;line-height:20px;font-size:10.5px;min-width:48px;">${statusLabel(t.status)}</span>`;

          const vramMb = Number(ru.gpu_mem_mb || 0);
          const metricTxt = t.status === "running" || t.status === "paused"
            ? (vramMb > 0 ? `显存 ${fmtMemShort(vramMb)}` : `CPU ${ru.cpu_percent ?? 0}%`)
            : (t.error_message ? "待满足" : "等待调度");

          let progPct = 0;
          let isOver = false;
          if ((t.status === "running" || t.status === "paused") && t.started_at && t.estimated_duration_minutes > 0) {
            const total = t.estimated_duration_minutes * 60;
            const elapsed = Math.max(0, nowSec - t.started_at);
            progPct = Math.min(100, Math.round((elapsed / total) * 100));
            isOver = elapsed > total;
          }

          return `
          <div class="dash-task-card st-${t.status}" onclick="openTaskLogs(${t.id})" data-tip="点击查看 #${t.id} ${esc(t.name)} 的实时输出与日志">
            <div class="dash-task-top">
              <div class="dash-task-title">
                <span class="dash-task-dot"></span>
                <span class="dash-task-title-text">#${t.id} ${esc(t.name)}</span>
              </div>
              <div class="dash-task-eta">${etaHtml}</div>
            </div>
            <div class="dash-task-bottom">
              <div class="dash-task-meta">
                <span class="dash-task-chip">${esc(t.server_name || "待分配")}</span>
                ${t.allocated_gpus ? `<span class="dash-task-chip gpu mono">G${esc(t.allocated_gpus)}</span>` : ""}
                <span class="mono">${esc(metricTxt)}</span>
                ${(t.created_by_display_name || t.created_by_username) ? `<span>· ${esc(t.created_by_display_name || t.created_by_username)}</span>` : ""}
              </div>
              <div class="dash-task-actions" onclick="event.stopPropagation()">
                <button type="button" class="btn-act-icon danger" onclick="controlTask(${t.id}, 'stop')" data-tip="停止任务" aria-label="停止任务"><svg viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="1.5"/></svg></button>
              </div>
            </div>
            ${progPct > 0 ? `<div class="dash-task-progress"><div class="dash-task-progress-fill${isOver ? " overtime" : ""}" style="width:${progPct}%;"></div></div>` : ""}
          </div>`;
        })
        .join("");
    }
  }

  const grid = document.getElementById("dashboardServers");
  const provFilter = state.dashboardProviderFilter || "all";
  const visibleServers = sortServersForUser(scopedServers).filter((srv) => {
    if (srv.provider === "colab" && !srv.colab_endpoint) return false;
    if (provFilter === "ssh" && (srv.provider || "ssh") === "colab") return false;
    if (provFilter === "colab" && srv.provider !== "colab") return false;
    return true;
  });
  if (!visibleServers.length) {
    const emptyMsg = provFilter === "colab"
      ? "当前无运行中的 Colab 算力实例（创建任务时选择「Google Colab 算力」即可按需拉起）。"
      : provFilter === "ssh"
      ? "暂无客机节点。点击左侧「算力管理」添加 SSH 服务器。"
      : "暂无算力节点。点击左侧「算力管理」添加 SSH 服务器或绑定 Google Colab 账号。";
    grid.innerHTML = `<div class="card empty-state" style="grid-column:1/-1;">${emptyMsg}</div>`;
    return;
  }

  grid.innerHTML = visibleServers
    .map((srv) => {
      const isOnline = srv.status === "online";
      const activeTasksCnt = Number(srv.active_tasks || 0);
      const taskPill = !isOnline
        ? `<span class="badge badge-stopped card-status-pill">任务：离线</span>`
        : activeTasksCnt > 0
        ? `<span class="badge badge-running card-status-pill">任务：运行中</span>`
        : `<span class="badge badge-stopped card-status-pill">任务：空闲</span>`;

      const isColab = srv.provider === "colab";
      const canManageSrv = !!(state.user && (state.user.role === "admin" || srv.owner_user_id === state.user.id));
      const colabEmail = srv.colab_account_email || ((state.colabAccounts || []).find((a) => Number(a.id) === Number(srv.colab_account_id)) || {}).email || "";
      const ownerLabel = srv.owner_display_name || srv.owner_username || "-";
      const subAddrHtml = isColab
        ? `使用账号: ${esc(colabEmail || "-")} · 创建人: ${esc(ownerLabel)}`
        : `${esc(srv.username)}@${esc(srv.host)}:${srv.port}`;
      let topRightMetaHtml = "";
      if (isColab) {
        if (activeTasksCnt === 0) {
          const autoStopMin = Number(srv.colab_auto_stop_minutes || 0);
          if (autoStopMin > 0) {
            const baseTs = Number(srv.idle_since || srv.updated_at || srv.created_at || 0);
            const remSec = baseTs ? Math.round(baseTs + autoStopMin * 60 - Date.now() / 1000) : autoStopMin * 60;
            let remText = "即将释放";
            if (remSec > 0) {
              const mins = Math.floor(remSec / 60);
              const secs = remSec % 60;
              remText = mins > 0 ? (secs > 0 ? `剩 ${mins}m ${secs}s 释放` : `剩 ${mins}m 释放`) : `剩 ${secs}s 释放`;
            }
            topRightMetaHtml = `<span class="mono" style="color:var(--text-muted);font-size:12px;">${remText}</span>`;
          } else {
            topRightMetaHtml = `<span class="mono" style="color:var(--text-muted);font-size:12px;">手动释放</span>`;
          }
        }
      } else {
        topRightMetaHtml = releaseBadgeHtml(srv);
      }

      const occEnabled = !srv.occupancy_config || srv.occupancy_config.enabled !== false;
      const occPill = isColab
        ? `<span class="badge badge-paused card-status-pill">Colab · ${esc(srv.colab_accelerator || "GPU")}</span>`
        : !isOnline
        ? `<span class="badge badge-stopped card-status-pill">保活：离线</span>`
        : !occEnabled
        ? `<span class="badge badge-stopped card-status-pill">保活：已关闭</span>`
        : srv.occupancy_status === "running"
        ? `<span class="badge badge-purple card-status-pill">保活：占用中</span>`
        : srv.occupancy_status === "error"
        ? `<span class="badge badge-failed card-status-pill">保活：异常</span>`
        : `<span class="badge badge-monitoring card-status-pill">保活：监测中</span>`;

      const envErrBadge = srv.env_status === "failed"
        ? envBadgeHtml(srv)
        : "";
      const colabReleaseBtn = isColab && canManageSrv
        ? `<button class="btn btn-xs btn-warning" onclick="event.stopPropagation();stopColabServer(${srv.id}, '${esc(srv.name)}')">释放</button>`
        : "";

      if (!isOnline) {
        return `
        <div class="card server-card-clickable" style="margin-bottom:0;" onclick="openServerDetail(${srv.id})">
          <div class="card-header" style="margin-bottom:8px;">
            <div>
              <div class="card-title">${esc(srv.name)} ${badgeHtml(srv.status)} ${topRightMetaHtml}</div>
              <div style="font-size:12px;color:var(--text-muted);" class="mono">${subAddrHtml}</div>
            </div>
          </div>
          <div class="card-tags-row">
            ${taskPill}
            ${occPill}
            ${envErrBadge}
            ${colabReleaseBtn}
          </div>
          <div class="offline-panel">
            <div>${isColab ? "正在连接 Colab 实例..." : "客机已离线，不显示过期监控数据"}</div>
            ${srv.last_error ? `<div style="margin-top:6px;font-size:12px;color:#f87171;">${esc(srv.last_error)}</div>` : ""}
          </div>
        </div>`;
      }

      const m = srv.last_metrics || {};
      const cpu = Number(m.cpu_percent || 0);
      const mem = Number(m.mem_percent || 0);
      const disk = Number(m.disk_percent || 0);
      const gpus = m.gpus || [];
      const gpuHtml = renderDashboardGpusHtml(gpus);

      return `
      <div class="card server-card-clickable" style="margin-bottom:0;" onclick="openServerDetail(${srv.id})">
        <div class="card-header" style="margin-bottom:8px;">
          <div>
            <div class="card-title">${esc(srv.name)} ${badgeHtml(srv.status)} ${topRightMetaHtml}</div>
            <div style="font-size:12px;color:var(--text-muted);" class="mono">${subAddrHtml}</div>
          </div>
        </div>
        <div class="card-tags-row">
          ${taskPill}
          ${occPill}
          ${envErrBadge}
          <button class="btn btn-xs" onclick="openWebSsh(${srv.id}, event)">SSH</button>
          <button class="btn btn-xs" onclick="openServerUploadModal(${srv.id}, event)">上传</button>
          ${colabReleaseBtn}
        </div>
        <div class="meter-row">
          <div class="meter-head"><span>CPU (${m.cpu_cores || "-"} 核, Load ${(m.load_avg || [0])[0]})</span><strong>${cpu}%</strong></div>
          <div class="meter-bar"><div class="meter-fill ${meterColor(cpu)}" style="width:${cpu}%"></div></div>
        </div>
        <div class="meter-row">
          <div class="meter-head"><span>内存 (${m.mem_used_mb || 0} / ${m.mem_total_mb || 0} MB)</span><strong>${mem}%</strong></div>
          <div class="meter-bar"><div class="meter-fill ${meterColor(mem)}" style="width:${mem}%"></div></div>
        </div>
        <div class="meter-row">
          <div class="meter-head"><span>磁盘 (${m.disk_used_gb || 0} / ${m.disk_total_gb || 0} GB)</span><strong>${disk}%</strong></div>
          <div class="meter-bar"><div class="meter-fill ${meterColor(disk)}" style="width:${disk}%"></div></div>
        </div>
        ${gpuHtml}
      </div>`;
    })
    .join("");
}

function fmtCompactDuration(totalSec) {
  const s = Math.max(0, Math.floor(totalSec));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${rem}s`;
  return `${rem}s`;
}

function fmtMemShort(mb) {
  const n = Number(mb || 0);
  if (n >= 1024) return `${(n / 1024).toFixed(1)}G`;
  return `${Math.round(n)}M`;
}

function taskEtaBadgeHtml(t) {
  if (!["running", "paused"].includes(t.status)) return "";
  const estMin = Number(t.estimated_duration_minutes || 0);
  if (!t.started_at || estMin <= 0) return "";
  const etaEnd = Number(t.started_at) + estMin * 60;
  const diff = Math.round(etaEnd - Date.now() / 1000);
  if (diff >= 0) {
    return `<div class="eta-countdown mono" data-eta-end="${etaEnd}">剩 ${fmtCompactDuration(diff)}</div>`;
  }
  return `<div class="eta-countdown overtime mono" data-eta-end="${etaEnd}">超时 +${fmtCompactDuration(-diff)}</div>`;
}

function taskUsageCellHtml(t) {
  const ru = t.resource_usage || {};
  const cuTxt = Number(t.consumed_cu || 0) > 0 ? ` · ${Number(t.consumed_cu).toFixed(2)} CU` : "";
  if (t.status === "running" || t.status === "paused") {
    return `
      <div class="mono" style="font-size:11.5px;">CPU ${ru.cpu_percent ?? 0}% · ${fmtMemShort(ru.rss_mb)} · V${fmtMemShort(ru.gpu_mem_mb)}${cuTxt}</div>
      ${taskEtaBadgeHtml(t)}`;
  }
  const hasDur = t.started_at && t.finished_at && t.finished_at >= t.started_at;
  const durStr = hasDur ? fmtCompactDuration(t.finished_at - t.started_at) : "";
  if (t.status === "completed") {
    return `<span class="mono" style="color:var(--text-muted);font-size:12px;">${durStr ? `耗时 ${durStr}${cuTxt}` : cuTxt ? cuTxt.slice(3) : "-"}</span>`;
  }
  if (t.status === "failed") {
    const codeTxt = t.exit_code !== null && t.exit_code !== undefined ? `码 ${t.exit_code}` : "异常";
    return `<span class="mono" style="color:#f87171;font-size:12px;">${codeTxt}${durStr ? ` · ${durStr}` : ""}${cuTxt}</span>`;
  }
  if (t.status === "stopped") {
    return `<span class="mono" style="color:var(--text-muted);font-size:12px;">${durStr ? `耗时 ${durStr}${cuTxt}` : cuTxt ? cuTxt.slice(3) : "-"}</span>`;
  }
  return `<span style="color:var(--text-muted);">-</span>`;
}

// Live 1-second countdown / overtime ticker
setInterval(() => {
  const nowSec = Date.now() / 1000;
  document.querySelectorAll("[data-eta-end]").forEach((el) => {
    const end = Number(el.dataset.etaEnd || 0);
    if (!end) return;
    const diff = Math.round(end - nowSec);
    if (diff >= 0) {
      el.classList.remove("overtime");
      el.textContent = `剩 ${fmtCompactDuration(diff)}`;
    } else {
      el.classList.add("overtime");
      el.textContent = `超时 +${fmtCompactDuration(-diff)}`;
    }
  });
}, 1000);

/* ---------------- Render Servers Table (with Drag-and-Drop Reorder) ---------------- */
let _dragServerId = null;

async function commitServerReorder(fromId, toId, insertAfter) {
  if (!fromId || !toId || fromId === toId) return;
  const list = [...state.servers];
  const fromIdx = list.findIndex((x) => x.id === fromId);
  if (fromIdx < 0) return;
  const [moved] = list.splice(fromIdx, 1);
  let targetIdx = list.findIndex((x) => x.id === toId);
  if (targetIdx < 0) return;
  if (insertAfter) targetIdx += 1;
  list.splice(targetIdx, 0, moved);

  // Optimistically apply new order across all views immediately
  state.servers = list;
  renderDashboard();
  renderServersTable();
  if (state.activeView === "occupancy") renderOccupancyServers();

  try {
    await api("/api/servers/reorder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server_ids: list.map((s) => s.id) }),
    });
    toast("客机排序已保存", "success");
  } catch (err) {
    toast(`排序保存失败: ${err.message}`, "error");
    fetchStateViaHttp();
  }
}

function bindServerDragHandlers(tbody) {
  const clearDropClasses = () => {
    tbody.querySelectorAll("tr").forEach((r) => r.classList.remove("srv-drop-before", "srv-drop-after", "srv-row-dragging"));
  };

  tbody.querySelectorAll("tr[data-server-id]").forEach((tr) => {
    const sid = Number(tr.dataset.serverId);

    // Desktop HTML5 drag & drop
    tr.addEventListener("dragstart", (e) => {
      _dragServerId = sid;
      tr.classList.add("srv-row-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", String(sid));
      }
    });

    tr.addEventListener("dragover", (e) => {
      if (!_dragServerId || _dragServerId === sid) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      const rect = tr.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      tr.classList.toggle("srv-drop-after", after);
      tr.classList.toggle("srv-drop-before", !after);
    });

    tr.addEventListener("dragleave", () => {
      tr.classList.remove("srv-drop-before", "srv-drop-after");
    });

    tr.addEventListener("drop", (e) => {
      e.preventDefault();
      const fromId = _dragServerId;
      const rect = tr.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      _dragServerId = null;
      clearDropClasses();
      if (fromId && fromId !== sid) {
        commitServerReorder(fromId, sid, after);
      }
    });

    tr.addEventListener("dragend", () => {
      _dragServerId = null;
      clearDropClasses();
    });

    // Mobile touch drag on the grip handle
    const handle = tr.querySelector(".drag-handle");
    if (handle) {
      let touchTargetId = null;
      let touchAfter = false;
      handle.addEventListener("touchstart", (e) => {
        if (e.touches.length !== 1) return;
        _dragServerId = sid;
        touchTargetId = null;
        tr.classList.add("srv-row-dragging");
      }, { passive: true });

      handle.addEventListener("touchmove", (e) => {
        if (!_dragServerId || e.touches.length !== 1) return;
        e.preventDefault();
        const t = e.touches[0];
        const el = document.elementFromPoint(t.clientX, t.clientY);
        const overRow = el ? el.closest("tr[data-server-id]") : null;
        tbody.querySelectorAll("tr").forEach((r) => r.classList.remove("srv-drop-before", "srv-drop-after"));
        if (overRow && Number(overRow.dataset.serverId) !== _dragServerId) {
          const rect = overRow.getBoundingClientRect();
          touchTargetId = Number(overRow.dataset.serverId);
          touchAfter = t.clientY > rect.top + rect.height / 2;
          overRow.classList.toggle("srv-drop-after", touchAfter);
          overRow.classList.toggle("srv-drop-before", !touchAfter);
        }
      }, { passive: false });

      handle.addEventListener("touchend", () => {
        const fromId = _dragServerId;
        const toId = touchTargetId;
        const after = touchAfter;
        _dragServerId = null;
        touchTargetId = null;
        clearDropClasses();
        if (fromId && toId && fromId !== toId) {
          commitServerReorder(fromId, toId, after);
        }
      });
    }
  });
}

function renderServersTable() {
  const tbody = document.getElementById("serversTableBody");
  const allSsh = state.servers.filter((s) => (s.provider || "ssh") !== "colab");
  const sshServers = sortServersForUser(filterResourcesByScopes(allSsh, state.serversScopes || [], "server"));
  const canDragSort = (state.serverSortMode || "custom") === "custom";
  const sumEl = document.getElementById("sshNodesSummary");
  if (sumEl) {
    const onlineCnt = sshServers.filter((s) => s.status === "online").length;
    sumEl.textContent = `${onlineCnt}/${sshServers.length} 在线`;
  }
  if (!sshServers.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-state">暂无匹配的客机节点</td></tr>`;
    return;
  }
  const gripSvg = `<svg viewBox="0 0 16 16"><circle cx="5" cy="3.5" r="1.3"/><circle cx="11" cy="3.5" r="1.3"/><circle cx="5" cy="8" r="1.3"/><circle cx="11" cy="8" r="1.3"/><circle cx="5" cy="12.5" r="1.3"/><circle cx="11" cy="12.5" r="1.3"/></svg>`;
  tbody.innerHTML = sshServers
    .map((s) => {
      const isOnline = s.status === "online";
      const m = s.last_metrics || {};
      const gpus = m.gpus || [];
      const gpuText = !isOnline ? "-" : formatGpuModelSummary(gpus);
      const releaseCell = releaseBadgeHtml(s);
      const canManage = !!(state.user && (state.user.role === "admin" || s.owner_user_id === state.user.id));
      return `
      <tr draggable="${canDragSort ? "true" : "false"}" data-server-id="${s.id}">
        <td>
          <div class="srv-name-cell">
            <span class="drag-handle" style="${canDragSort ? "" : "opacity:0.25;cursor:not-allowed;"}" title="${canDragSort ? "拖动调整客机顺序" : "点击「剩余时间」恢复默认顺序后可拖动"}">${gripSvg}</span>
            <div>
              <div style="font-weight:600;">${esc(s.name)}${s.use_proxy ? ` <span class="badge badge-purple" style="min-width:40px;height:18px;line-height:18px;font-size:10px;margin-left:4px;" data-tip="代理: ${esc(s.proxy_name || "自定义")} (${esc(s.proxy_url || "系统代理")})">${esc(s.proxy_name || "代理")}</span>` : ""}</div>
              <div class="mono" style="color:var(--text-muted);font-size:11px;">${esc(s.username)}@${esc(s.host)}:${s.port}</div>
            </div>
          </div>
        </td>
        <td style="font-size:12.5px;color:var(--text-muted);">${esc(s.owner_display_name || s.owner_username || "-")}</td>
        <td>${badgeHtml(s.status)}</td>
        <td>${envBadgeHtml(s)}</td>
        <td>${releaseCell}</td>
        <td><span class="truncate" style="max-width:190px;" data-full="${esc(gpuText)}">${esc(gpuText)}</span></td>
        <td class="mono">${s.active_tasks || 0} 个运行中</td>
        <td>
          <div class="action-row">
            ${s.provider === "colab"
              ? (s.colab_endpoint
                  ? `<button class="btn btn-xs btn-warning" onclick="stopColabServer(${s.id}, '${esc(s.name)}')">停机</button>`
                  : `<button class="btn btn-xs btn-success" onclick="startColabServer(${s.id}, '${esc(s.name)}')">开机</button>`)
              : ""}
            <button class="btn btn-xs btn-primary" onclick="openServerDetail(${s.id})">详情</button>
            <button class="btn btn-xs" onclick="openWebSsh(${s.id})">SSH</button>
            <button class="btn btn-xs" onclick="testServer(${s.id})">测试</button>
            ${canManage ? `<button class="btn btn-xs" onclick="openServerModal(${s.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="deleteServer(${s.id}, '${esc(s.name)}')">删除</button>` : ""}
          </div>
        </td>
      </tr>`;
    })
    .join("");
  bindServerDragHandlers(tbody);
}

/* ---------------- Render Tasks Table (Scrollable Lazy-Load) ---------------- */
function renderTasks() {
  const tbody = document.getElementById("tasksTableBody");
  const footer = document.getElementById("tasksLazyFooter");
  syncTaskServerFilterOptions();
  const filtered = getFilteredTasks();

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无匹配的训练任务</td></tr>`;
    if (footer) footer.textContent = "";
    return;
  }

  const limit = state.taskVisibleLimit || 30;
  const visible = filtered.slice(0, limit);

  tbody.innerHTML = visible
    .map((t) => {
      const usageHtml = taskUsageCellHtml(t);

      const colabTip = (t.notes && (t.notes.includes("[自动降级:") || t.notes.includes("[实测显卡"))) ? ` data-tip="${esc(t.notes)}"` : "";
      const modeBadge =
        t.assign_mode === "auto"
          ? `<span class="badge badge-cyan">自动</span>`
          : t.assign_mode === "colab"
          ? `<span class="badge badge-paused"${colabTip}>Colab${t.colab_accelerator ? `·${esc(t.colab_accelerator)}` : ""}</span>`
          : `<span class="badge badge-purple">手动</span>`;

      const riskBadge = t.deadline_risk
        ? ` <span class="badge badge-failed" data-tip="预计结束时间超出客机释放时间">超期风险</span>`
        : t.status === "queued" && t.error_message
        ? ` <span class="badge badge-failed" data-tip="${esc(t.error_message)}">不可满足</span>`
        : "";

      // 2-zone aligned action bar: [right-aligned lifecycle controls] | [Output/Log] [Edit icon] [Delete icon]
      const ctrlBtns = [];
      if (["pending", "stopped", "failed"].includes(t.status)) {
        ctrlBtns.push(`<button class="btn btn-xs btn-success" onclick="controlTask(${t.id}, 'start')">启动</button>`);
      } else if (t.status === "running") {
        ctrlBtns.push(`<button class="btn btn-xs btn-warning" onclick="controlTask(${t.id}, 'pause')">暂停</button>`);
      } else if (t.status === "paused") {
        ctrlBtns.push(`<button class="btn btn-xs btn-success" onclick="controlTask(${t.id}, 'resume')">恢复</button>`);
      }
      if (["running", "paused", "queued", "uploading"].includes(t.status)) {
        ctrlBtns.push(`<button class="btn btn-xs btn-danger" onclick="controlTask(${t.id}, 'stop')">停止</button>`);
      }

      const logLabel = ["completed", "failed", "stopped"].includes(t.status) ? "输出" : "日志";
      const actionsHtml = `<div class="task-act-bar">
        <div class="task-act-ctrl">${ctrlBtns.join("")}</div>
        <span class="task-act-sep"></span>
        <div class="task-act-common">
          <button type="button" class="btn-act-ghost" onclick="openTaskLogs(${t.id})" data-tip="查看任务输出与日志">${logLabel}</button>
          <button type="button" class="btn-act-icon" onclick="openTaskModal(${t.id})" data-tip="编辑任务" aria-label="编辑任务"><svg viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/></svg></button>
          <button type="button" class="btn-act-icon danger" onclick="deleteTask(${t.id}, '${esc(t.name)}')" data-tip="删除任务" aria-label="删除任务"><svg viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg></button>
        </div>
      </div>`;

      return `
      <tr>
        <td>
          <div class="task-name-link" onclick="openTaskLogs(${t.id})" title="点击查看任务结果输出与日志">#${t.id} ${esc(t.name)}</div>
          <span class="mono truncate" style="color:var(--text-muted);font-size:11px;" data-full="${esc(t.command)}">${esc(t.command)}</span>
        </td>
        <td>${badgeHtml(t.status)}${riskBadge}</td>
        <td>${modeBadge} ${esc(t.server_name || "待分配")} ${t.allocated_gpus ? `<span class="mono" style="color:#67e8f9;">[G${esc(t.allocated_gpus)}]</span>` : ""}</td>
        <td class="mono">${t.gpu_count}G · ${t.cpu_cores}C · ${t.estimated_duration_minutes || 0}m · P${t.priority}</td>
        <td>${usageHtml}</td>
        <td>${esc(t.created_by_display_name || t.created_by_username || "-")}</td>
        <td>${actionsHtml}</td>
      </tr>`;
    })
    .join("");

  if (footer) {
    footer.textContent = visible.length < filtered.length
      ? `已显示 ${visible.length} / ${filtered.length} 条，向下滚动自动加载更多...`
      : `共 ${filtered.length} 条任务`;
  }
}

(function initTasksLazyScroll() {
  const box = document.getElementById("tasksScrollBox");
  if (!box) return;
  box.addEventListener("scroll", () => {
    if (box.scrollTop + box.clientHeight >= box.scrollHeight - 80) {
      const filteredLen = getFilteredTasks().length;
      const cur = state.taskVisibleLimit || 30;
      if (cur < filteredLen) {
        state.taskVisibleLimit = cur + 30;
        renderTasks();
      }
    }
  });
})();

/* ---------------- Occupancy View (Redesigned with Switches & Live Sliders) ---------------- */
function syncOccSlider(prefix, kind, val) {
  const badge = document.getElementById(`${prefix}_${kind}_val`);
  if (!badge) return;
  if (kind === "gpu_mem_pct") {
    badge.textContent = Number(val) === 0 ? "0% (仅算力)" : `${val}%`;
  } else {
    badge.textContent = `${val}%`;
  }
}

function toggleOccSubcard(prefix, block) {
  const chk = document.getElementById(`${prefix}_${block}_enabled`);
  const card = document.getElementById(`${prefix}_${block}_card`);
  if (chk && card) {
    card.classList.toggle("disabled-block", !chk.checked);
  }
}

function occupancyFieldsHtml(prefix, cfg, saveBtnHtml = "") {
  const gpuMemPct = Math.round(Number(cfg.gpu_memory_ratio ?? 0.05) * 100);
  const gpuUtil = Number(cfg.gpu_util_target ?? 30);
  const cpuUtil = Number(cfg.cpu_util_target ?? 25);

  const isServerOcc = prefix.startsWith("socc_");
  const serverIdFromPrefix = isServerOcc ? Number(prefix.slice(5)) : null;
  const enabledOnChange = isServerOcc ? ` onchange="saveServerOccupancy(${serverIdFromPrefix}, true)"` : "";

  return `
    <div class="occ-topbar">
      <label class="switch">
        <input type="checkbox" id="${prefix}_enabled" ${cfg.enabled ? "checked" : ""}${enabledOnChange} />
        <span class="switch-track"></span>
        <span>启用自动空闲守护</span>
      </label>
      <div style="display:flex;align-items:center;gap:8px;">
        <span style="font-size:12px;color:var(--text-muted);white-space:nowrap;">空闲触发延迟</span>
        <div class="input-unit-wrap" style="width:105px;">
          <input type="number" id="${prefix}_idle" value="${cfg.idle_threshold_seconds ?? 5}" min="0" max="86400" />
          <span class="input-unit">秒</span>
        </div>
      </div>
    </div>

    <div class="occ-panel-grid">
      <!-- GPU Subcard -->
      <div class="occ-subcard ${cfg.gpu_enabled ? "" : "disabled-block"}" id="${prefix}_gpu_card">
        <div class="occ-subhead">
          <span class="occ-subtitle">GPU 守护策略</span>
          <label class="switch">
            <input type="checkbox" id="${prefix}_gpu_enabled" ${cfg.gpu_enabled ? "checked" : ""} onchange="toggleOccSubcard('${prefix}', 'gpu')" />
            <span class="switch-track"></span>
          </label>
        </div>

        <div class="slider-field">
          <div class="slider-head">
            <span>目标算力利用率</span>
            <span class="slider-val" id="${prefix}_gpu_util_val">${gpuUtil}%</span>
          </div>
          <input type="range" id="${prefix}_gpu_util" min="5" max="95" step="5" value="${gpuUtil}"
                 oninput="syncOccSlider('${prefix}', 'gpu_util', this.value)" />
        </div>

        <div class="slider-field">
          <div class="slider-head">
            <span>目标显存占用</span>
            <span class="slider-val" id="${prefix}_gpu_mem_pct_val">${gpuMemPct === 0 ? "0% (仅算力)" : `${gpuMemPct}%`}</span>
          </div>
          <input type="range" id="${prefix}_gpu_mem_pct" min="0" max="95" step="5" value="${gpuMemPct}"
                 oninput="syncOccSlider('${prefix}', 'gpu_mem_pct', this.value)" />
        </div>

        <div class="form-group" style="margin-bottom:0;">
          <label>作用 GPU 卡号（auto 为全部）</label>
          <input type="text" id="${prefix}_gpu_indices" value="${esc(cfg.gpu_indices || "auto")}" class="mono" placeholder="auto 或 0,1" />
        </div>
      </div>

      <!-- CPU & Memory Subcard -->
      <div class="occ-subcard ${cfg.cpu_enabled ? "" : "disabled-block"}" id="${prefix}_cpu_card">
        <div class="occ-subhead">
          <span class="occ-subtitle">CPU 与内存策略</span>
          <label class="switch">
            <input type="checkbox" id="${prefix}_cpu_enabled" ${cfg.cpu_enabled ? "checked" : ""} onchange="toggleOccSubcard('${prefix}', 'cpu')" />
            <span class="switch-track"></span>
          </label>
        </div>

        <div class="slider-field">
          <div class="slider-head">
            <span>目标 CPU 利用率</span>
            <span class="slider-val" id="${prefix}_cpu_util_val">${cpuUtil}%</span>
          </div>
          <input type="range" id="${prefix}_cpu_util" min="5" max="95" step="5" value="${cpuUtil}"
                 oninput="syncOccSlider('${prefix}', 'cpu_util', this.value)" />
        </div>

        <div class="mini-grid-2" style="margin-top:auto;">
          <div class="form-group" style="margin-bottom:0;">
            <label>占用核心数</label>
            <div class="input-unit-wrap">
              <input type="number" id="${prefix}_cpu_cores" value="${cfg.cpu_cores ?? 2}" min="1" max="256" />
              <span class="input-unit">核</span>
            </div>
          </div>
          <div class="form-group" style="margin-bottom:0;">
            <label>预留内存</label>
            <div class="input-unit-wrap">
              <input type="number" id="${prefix}_mem_mb" value="${cfg.memory_mb ?? 512}" min="0" max="1048576" />
              <span class="input-unit">MB</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="occ-footbar">
      <div class="py-wrap">
        <label>Python 路径</label>
        <input type="text" id="${prefix}_py" value="${esc(cfg.python_path || "python3")}" class="mono" placeholder="python3" />
      </div>
      ${saveBtnHtml}
    </div>`;
}

function readOccupancyFields(prefix) {
  const memPct = Number(document.getElementById(`${prefix}_gpu_mem_pct`).value || 0);
  return {
    enabled: document.getElementById(`${prefix}_enabled`).checked,
    idle_threshold_seconds: Number(document.getElementById(`${prefix}_idle`).value ?? 5),
    gpu_enabled: document.getElementById(`${prefix}_gpu_enabled`).checked,
    gpu_indices: document.getElementById(`${prefix}_gpu_indices`).value.trim() || "auto",
    gpu_memory_ratio: Number((memPct / 100).toFixed(2)),
    gpu_util_target: Number(document.getElementById(`${prefix}_gpu_util`).value || 30),
    cpu_enabled: document.getElementById(`${prefix}_cpu_enabled`).checked,
    cpu_cores: Number(document.getElementById(`${prefix}_cpu_cores`).value || 2),
    cpu_util_target: Number(document.getElementById(`${prefix}_cpu_util`).value || 25),
    memory_mb: Number(document.getElementById(`${prefix}_mem_mb`).value ?? 512),
    python_path: document.getElementById(`${prefix}_py`).value.trim() || "python3",
  };
}

function toggleGlobalOccPanel() {
  const card = document.getElementById("globalOccCard");
  const body = document.getElementById("globalOccBody");
  const btn = document.getElementById("globalOccSaveBtn");
  const hint = document.getElementById("globalOccHint");
  if (!card || !body) return;
  const willExpand = !card.classList.contains("expanded");
  card.classList.toggle("expanded", willExpand);
  body.style.display = willExpand ? "block" : "none";
  if (btn) btn.style.display = willExpand ? "inline-flex" : "none";
  if (hint) hint.textContent = willExpand ? "点击收起" : "点击展开";
}

function renderGlobalOccupancy() {
  if (!state.globalOccupancy) return;
  document.getElementById("globalOccupancyForm").innerHTML = occupancyFieldsHtml("gocc", state.globalOccupancy);
}

function renderOccupancyServers() {
  const grid = document.getElementById("occupancyServersGrid");
  const isAdmin = !!(state.user && state.user.role === "admin");
  const myUid = state.user ? state.user.id : null;
  const manageableServers = (state.servers || []).filter(
    (s) => (s.provider || "ssh") !== "colab" && (isAdmin || (myUid && s.owner_user_id === myUid))
  );
  if (!manageableServers.length) {
    grid.innerHTML = `<div class="card empty-state" style="grid-column:1/-1;">暂无您创建的客机节点（仅创建人或管理员可配置空闲保活占用）</div>`;
    return;
  }
  grid.innerHTML = manageableServers
    .map((s) => {
      const cfg = s.occupancy_config || {};
      const prefix = `socc_${s.id}`;
      const statusBadge =
        s.status !== "online"
          ? badgeHtml("offline")
          : (s.active_tasks || 0) > 0
          ? `<span class="badge badge-running">任务中</span>`
          : s.occupancy_status === "running"
          ? `<span class="badge badge-purple">占用守护</span>`
          : badgeHtml(s.occupancy_status || "stopped");
      const saveBtn = `<button class="btn btn-sm btn-primary" onclick="saveServerOccupancy(${s.id}, true)">保存并应用</button>`;
      return `
      <div class="card" style="margin-bottom:0;">
        <div class="card-header">
          <div>
            <div class="card-title">${esc(s.name)} <span id="occ_badge_${s.id}">${statusBadge}</span></div>
            <div id="occ_meta_${s.id}" style="font-size:12px;color:var(--text-muted);" class="mono">PID: ${s.occupancy_pid || "-"} · 版本: ${esc(s.occupancy_deployed_hash || "自动部署")}</div>
          </div>
          <div class="action-row">
            <button class="btn btn-xs" onclick="viewOccLogs(${s.id}, '${esc(s.name)}')">日志</button>
          </div>
        </div>
        ${s.occupancy_error ? `<div style="margin-bottom:10px;font-size:12px;color:#f87171;">${esc(s.occupancy_error)}</div>` : ""}
        ${occupancyFieldsHtml(prefix, cfg, saveBtn)}
      </div>`;
    })
    .join("");
}

async function saveGlobalOccupancy() {
  try {
    const body = readOccupancyFields("gocc");
    state.globalOccupancy = await api("/api/settings/occupancy/update", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast("全局默认占用参数已保存", "success");
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

async function saveServerOccupancy(serverId, applyNow) {
  try {
    const body = readOccupancyFields(`socc_${serverId}`);
    const res = await api(`/api/servers/${serverId}/occupancy/update?apply_now=${applyNow}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast(res.message || "已保存", "success");
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

async function occAction(serverId, action) {
  try {
    const res = await api(`/api/servers/${serverId}/occupancy/action`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
    toast(res.message, res.ok ? "success" : "error");
    setTimeout(() => {
      if (state.activeView === "occupancy") renderOccupancyServers();
    }, 400);
  } catch (err) {
    toast(`操作失败: ${err.message}`, "error");
  }
}

async function viewOccLogs(serverId, name) {
  stopLogPollTimer();
  state.logLivePaused = false;
  document.getElementById("logModalTitle").textContent = `空闲占用程序日志 - ${name}`;
  document.getElementById("logModalMeta").innerHTML = "";
  setLogLiveIndicator(true, true);
  const pre = document.getElementById("logModalContent");
  pre.textContent = "加载中...";
  openModal("logModal");

  const pull = async (forceBottom) => {
    const nearBottom = forceBottom || (pre.scrollHeight - pre.scrollTop - pre.clientHeight < 60);
    try {
      const res = await api(`/api/servers/${serverId}/occupancy/logs?lines=250`);
      pre.textContent = res.logs || "(暂无日志)";
      if (nearBottom) pre.scrollTop = pre.scrollHeight;
    } catch (err) {
      if (forceBottom) pre.textContent = `获取失败: ${err.message}`;
    }
  };
  state.logLivePullFn = () => pull(true);
  await pull(true);
  state.logPollTimer = setInterval(() => {
    if (!document.getElementById("logModal").classList.contains("open")) {
      stopLogPollTimer();
      return;
    }
    if (!state.logLivePaused) pull(false);
  }, 2500);
}

/* ---------------- Server CRUD + SSH Command Auto-Parse ---------------- */
function parseSshCommandString(raw) {
  const s = (raw || "").trim();
  if (!s) return null;
  let port = null;
  let password = null;
  let username = "";
  let host = "";

  // Extract optional sshpass -p 'pw' / -p pw
  const pwMatch = s.match(/sshpass\s+-p\s+(?:'([^']*)'|"([^"]*)"|(\S+))/i);
  if (pwMatch) {
    password = pwMatch[1] ?? pwMatch[2] ?? pwMatch[3] ?? null;
  }

  // Extract -p <port> or --port <port>
  const pMatch = s.match(/(?:^|\s)(?:-p|--port)\s*=?\s*(\d{1,5})(?:\s|$)/);
  if (pMatch) {
    port = Number(pMatch[1]);
  }

  // Extract user@host(:port)
  const uhMatch = s.match(/([A-Za-z0-9._-]+)@([A-Za-z0-9._:-]+)/);
  if (uhMatch) {
    username = uhMatch[1];
    let hostPart = uhMatch[2];
    if (hostPart.includes(":") && !hostPart.includes("::")) {
      const idx = hostPart.lastIndexOf(":");
      const maybePort = hostPart.slice(idx + 1);
      if (/^\d{1,5}$/.test(maybePort)) {
        if (!port) port = Number(maybePort);
        hostPart = hostPart.slice(0, idx);
      }
    }
    host = hostPart;
  } else if (/^ssh\s+/i.test(s)) {
    // Fallback: ssh -p 6988 -l user host
    const lMatch = s.match(/(?:^|\s)-l\s+(\S+)/);
    if (lMatch) username = lMatch[1];
    const tokens = s.replace(/^ssh\s+/i, "").split(/\s+/);
    for (let i = 0; i < tokens.length; i++) {
      if (tokens[i] === "-p" || tokens[i] === "-l" || tokens[i] === "-i") {
        i++;
        continue;
      }
      if (!tokens[i].startsWith("-")) {
        host = tokens[i];
        break;
      }
    }
  }

  if (!host && !username) return null;
  return { host, port: port || 22, username, password };
}

function tryParseSshCommand(raw, showFeedback = false) {
  const parsed = parseSshCommandString(raw);
  if (!parsed) {
    if (showFeedback && (raw || "").trim()) {
      toast("未识别到有效的 SSH 命令（示例：ssh user@host -p 6988）", "error");
    }
    return false;
  }
  if (parsed.host) document.getElementById("srvHost").value = parsed.host;
  if (parsed.port) document.getElementById("srvPort").value = parsed.port;
  if (parsed.username) document.getElementById("srvUser").value = parsed.username;
  if (parsed.password) document.getElementById("srvPass").value = parsed.password;
  if (showFeedback) {
    toast(`已自动填入：${parsed.username ? parsed.username + "@" : ""}${parsed.host}:${parsed.port}`, "success");
  }
  return true;
}

function handleSshFieldPaste(ev) {
  const pasted = (ev.clipboardData || window.clipboardData).getData("text") || "";
  if (pasted.includes("@") || /^\s*ssh\s+/i.test(pasted)) {
    if (tryParseSshCommand(pasted, true)) {
      ev.preventDefault();
    }
  }
}

/* ---------------- Network Proxy Management ---------------- */
async function loadProxies() {
  try {
    state.proxies = await api("/api/proxies");
    renderProxiesTable();
    populateProxySelect();
  } catch (err) {
    toast(`加载代理列表失败: ${err.message}`, "error");
  }
}

function populateProxySelect(selectedId = undefined) {
  const proxies = state.proxies || [];
  const buildOpts = (curVal) =>
    `<option value="">直连</option>` +
    proxies
      .map((p) => `<option value="${p.id}" ${curVal === String(p.id) ? "selected" : ""}>${esc(p.name)} (${esc(p.url)})</option>`)
      .join("");

  const srvSel = document.getElementById("srvProxyId");
  if (srvSel) {
    const curVal = selectedId !== undefined ? (selectedId ? String(selectedId) : "") : srvSel.value;
    srvSel.innerHTML = buildOpts(curVal);
  }
  const llmSel = document.getElementById("llmProxyId");
  if (llmSel) {
    const curVal = llmSel.value;
    llmSel.innerHTML = buildOpts(curVal);
  }
}

function renderProxiesTable() {
  const tbody = document.getElementById("proxiesTableBody");
  if (!tbody) return;
  const list = state.proxies || [];
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty-state" style="padding:26px;">暂无代理配置，请在上方添加 HTTP / SOCKS5 代理</td></tr>`;
    return;
  }
  tbody.innerHTML = list
    .map((p) => {
      const authHtml = p.username || p.has_password
        ? `<span class="mono" style="font-size:12.5px;color:var(--text);">${esc(p.username || "已设密")}</span>`
        : `<span style="color:var(--text-muted);font-size:12px;">无认证</span>`;
      return `
      <tr>
        <td style="font-weight:600;">${esc(p.name)}</td>
        <td class="mono" style="font-size:12px;color:var(--text-muted);">${esc(p.url)}</td>
        <td>${authHtml}</td>
        <td style="text-align:right;">
          <div class="action-row" style="justify-content:flex-end;">
            <button class="btn btn-xs" onclick="testProxy(${p.id})">测试</button>
            <button class="btn btn-xs" onclick="editProxy(${p.id})">编辑</button>
            <button class="btn btn-xs btn-danger" onclick="deleteProxy(${p.id}, '${esc(p.name)}')">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");
}

function openProxyModal() {
  resetProxyForm();
  openModal("proxyModal");
  loadProxies();
}

function resetProxyForm() {
  const form = document.getElementById("proxyForm");
  if (form) form.reset();
  const idEl = document.getElementById("proxyEditId");
  if (idEl) idEl.value = "";
  const btn = document.getElementById("proxySubmitBtn");
  if (btn) btn.textContent = "+ 添加代理";
  const hint = document.getElementById("proxyPwHint");
  if (hint) hint.textContent = "（可选）";
  const cancelBtn = document.getElementById("proxyCancelEditBtn");
  if (cancelBtn) cancelBtn.style.display = "none";
}

function editProxy(id) {
  const p = (state.proxies || []).find((x) => x.id === id);
  if (!p) return;
  document.getElementById("proxyEditId").value = String(p.id);
  document.getElementById("proxyName").value = p.name;
  document.getElementById("proxyUrl").value = p.url;
  document.getElementById("proxyUser").value = p.username || "";
  document.getElementById("proxyPass").value = "";
  const hint = document.getElementById("proxyPwHint");
  if (hint) hint.textContent = p.has_password ? "（留空则不修改）" : "（可选）";
  document.getElementById("proxySubmitBtn").textContent = "保存修改";
  document.getElementById("proxyCancelEditBtn").style.display = "inline-flex";
}

async function submitProxyForm(e) {
  e.preventDefault();
  const pid = document.getElementById("proxyEditId").value;
  const pw = document.getElementById("proxyPass").value;
  const payload = {
    name: document.getElementById("proxyName").value.trim(),
    url: document.getElementById("proxyUrl").value.trim(),
    username: document.getElementById("proxyUser").value.trim(),
  };
  if (pw) payload.password = pw;
  try {
    if (pid) {
      await api(`/api/proxies/${pid}/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("代理配置已更新", "success");
    } else {
      await api("/api/proxies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("代理配置已添加", "success");
    }
    resetProxyForm();
    await loadProxies();
  } catch (err) {
    toast(`保存代理失败: ${err.message}`, "error");
  }
}

async function testProxy(id) {
  try {
    toast("正在测试代理连通性...");
    const res = await api(`/api/proxies/${id}/test`, { method: "POST" });
    toast(res.message, res.ok ? "success" : "error");
  } catch (err) {
    toast(`测试失败: ${err.message}`, "error");
  }
}

async function deleteProxy(id, name) {
  if (!(await confirmAction({ title: "确认删除代理", message: `确定删除代理「${name}」吗？使用该代理的客机将切换为直连。`, confirmText: "确认删除", danger: true }))) return;
  try {
    await api(`/api/proxies/${id}/delete`, { method: "POST" });
    toast("代理已删除", "success");
    await loadProxies();
    fetchStateViaHttp();
  } catch (err) {
    toast(`删除失败: ${err.message}`, "error");
  }
}

function setServerAuthType(mode) {
  const isKey = mode === "key";
  const sid = document.getElementById("srvId").value;
  const existing = sid ? state.servers.find((x) => String(x.id) === String(sid)) : null;
  document.getElementById("srvAuthType").value = isKey ? "key" : "password";
  document.getElementById("srvAuthPwBtn").classList.toggle("active", !isKey);
  document.getElementById("srvAuthKeyBtn").classList.toggle("active", isKey);
  document.getElementById("srvPasswordGroup").style.display = isKey ? "none" : "block";
  document.getElementById("srvKeyGroup").style.display = isKey ? "block" : "none";
  document.getElementById("srvPass").required = !isKey && !sid;
  const keyNeedReq = isKey && !(existing && existing.has_ssh_key);
  document.getElementById("srvSshKey").required = keyNeedReq;
  document.getElementById("srvKeyHint").textContent = keyNeedReq ? "*" : "(已配置私钥，留空则不修改)";
}

function handleSshKeyFileUpload(input) {
  const file = input && input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    document.getElementById("srvSshKey").value = String(reader.result || "").trim();
    toast(`已载入私钥文件: ${file.name}`, "success");
  };
  reader.readAsText(file);
  input.value = "";
}

async function generateSshKeyPairForServer() {
  try {
    const name = (document.getElementById("srvName").value || "").trim();
    const res = await api("/api/ssh/keygen", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ comment: name ? `clusterpilot-${name}` : "clusterpilot" }),
    });
    document.getElementById("srvSshKey").value = res.private_key || "";
    document.getElementById("srvGeneratedPubKey").value = res.public_key || "";
    document.getElementById("srvPubKeyBox").style.display = "block";
    document.getElementById("srvSshPassphrase").value = "";
    toast("已生成 Ed25519 密钥对，请复制公钥配置到客机 authorized_keys", "success");
  } catch (err) {
    toast(`生成失败: ${err.message}`, "error");
  }
}

async function copyGeneratedSshPubKey() {
  const pub = document.getElementById("srvGeneratedPubKey").value;
  if (!pub) return;
  try {
    await navigator.clipboard.writeText(pub);
    toast("公钥已复制到剪贴板", "success");
  } catch {
    document.getElementById("srvGeneratedPubKey").select();
    document.execCommand("copy");
    toast("公钥已复制", "success");
  }
}

function setServerReleaseMode(mode) {
  const isRel = mode === "rel";
  const dt = document.getElementById("srvReleaseAt");
  const relBox = document.getElementById("srvReleaseRelBox");
  const btn = document.getElementById("srvReleaseModeToggle");
  if (!dt || !relBox || !btn) return;
  dt.style.display = isRel ? "none" : "block";
  relBox.style.display = isRel ? "grid" : "none";
  btn.textContent = isRel ? "按日期时间" : "按剩余时长";
  if (isRel) {
    if (dt.value) {
      const diffSec = Math.max(0, Math.floor((new Date(dt.value).getTime() - Date.now()) / 1000));
      document.getElementById("srvRelDays").value = Math.floor(diffSec / 86400) || "";
      document.getElementById("srvRelHours").value = Math.floor((diffSec % 86400) / 3600) || "";
      document.getElementById("srvRelMins").value = Math.floor((diffSec % 3600) / 60) || "";
    } else {
      document.getElementById("srvRelDays").value = "";
      document.getElementById("srvRelHours").value = "";
      document.getElementById("srvRelMins").value = "";
    }
  }
}

function toggleServerReleaseMode() {
  const relBox = document.getElementById("srvReleaseRelBox");
  const isCurrentlyRel = relBox && relBox.style.display !== "none";
  setServerReleaseMode(isCurrentlyRel ? "date" : "rel");
}

function syncServerReleaseFromRel() {
  const d = Math.max(0, Number(document.getElementById("srvRelDays").value || 0));
  const h = Math.max(0, Number(document.getElementById("srvRelHours").value || 0));
  const m = Math.max(0, Number(document.getElementById("srvRelMins").value || 0));
  const totalSec = d * 86400 + h * 3600 + m * 60;
  const dt = document.getElementById("srvReleaseAt");
  if (!dt) return;
  if (totalSec <= 0) {
    dt.value = "";
  } else {
    dt.value = toLocalDatetimeInput(Math.floor(Date.now() / 1000) + totalSec);
  }
}

function toggleComputeCard(cardId) {
  const card = document.getElementById(cardId);
  if (card) card.classList.toggle("collapsed");
}

function setAddComputeTab(tab) {
  const isColab = tab === "colab";
  const tabSsh = document.getElementById("computeTabSsh");
  const tabColab = document.getElementById("computeTabColab");
  const form = document.getElementById("serverForm");
  const colabPane = document.getElementById("colabBindPane");
  const saveBtn = document.getElementById("serverModalSaveBtn");
  const bindBtn = document.getElementById("colabModalBindBtn");
  if (tabSsh) tabSsh.classList.toggle("active", !isColab);
  if (tabColab) tabColab.classList.toggle("active", isColab);
  if (form) form.style.display = isColab ? "none" : "flex";
  if (colabPane) colabPane.style.display = isColab ? "flex" : "none";
  if (saveBtn) saveBtn.style.display = isColab ? "none" : "inline-flex";
  if (bindBtn) bindBtn.style.display = isColab ? "inline-flex" : "none";
  const occGrp = document.getElementById("srvOccHeaderGroup");
  if (occGrp) occGrp.style.display = isColab ? "none" : "inline-flex";
  if (isColab) {
    renderColabModalContent();
    updateColabBindBtnState();
  }
}

function updateColabBindBtnState() {
  const btn = document.getElementById("colabModalBindBtn");
  const inp = document.getElementById("colabOAuthCode");
  if (btn && inp) {
    btn.disabled = !inp.value.trim();
  }
}

let _srvReminderHours = [24];

function renderSrvReminderChips() {
  const box = document.getElementById("srvReminderChips");
  if (!box) return;
  if (!_srvReminderHours.length) {
    box.innerHTML = `<span style="color:var(--text-muted);font-size:12px;">暂无提醒时间点</span>`;
    return;
  }
  box.innerHTML = _srvReminderHours
    .map((h) => `<span class="ss-chip">到期前 ${h} 小时 <span class="ss-chip-x" onclick="removeSrvReminderHour(${h})">&times;</span></span>`)
    .join("");
}

function toggleSrvReminderEnabled() {
  const en = document.getElementById("srvReminderEnabled");
  const body = document.getElementById("srvReminderBody");
  if (!en || !body) return;
  body.style.opacity = en.checked ? "1" : "0.45";
  body.style.pointerEvents = en.checked ? "auto" : "none";
  if (en.checked && !_srvReminderHours.length) {
    _srvReminderHours = [24];
    renderSrvReminderChips();
  }
}

function addSrvReminderHour() {
  const inp = document.getElementById("srvReminderAddInput");
  if (!inp) return;
  const val = Number(inp.value);
  if (!val || val <= 0 || val > 720) {
    toast("请输入 0.5 ~ 720 之间的小时数", "error");
    return;
  }
  const rounded = Math.round(val * 100) / 100;
  if (!_srvReminderHours.includes(rounded)) {
    _srvReminderHours = [..._srvReminderHours, rounded].sort((a, b) => b - a);
    renderSrvReminderChips();
  }
  inp.value = "";
}

function removeSrvReminderHour(h) {
  _srvReminderHours = _srvReminderHours.filter((x) => x !== h);
  renderSrvReminderChips();
}

async function openServerModal(serverId = null) {
  document.getElementById("serverForm").reset();
  document.getElementById("srvId").value = serverId || "";
  document.getElementById("srvPubKeyBox").style.display = "none";
  document.getElementById("srvGeneratedPubKey").value = "";
  const switchWrap = document.getElementById("computeProviderSwitchWrap");
  if (!state.proxies) {
    await loadProxies();
  }
  if (serverId) {
    const s = state.servers.find((x) => x.id === serverId);
    if (!s) return;
    if (switchWrap) switchWrap.style.display = "none";
    setAddComputeTab("ssh");
    document.getElementById("serverModalTitle").textContent = `编辑算力节点 - ${s.name}`;
    document.getElementById("srvName").value = s.name;
    document.getElementById("srvHost").value = s.host;
    document.getElementById("srvPort").value = s.port;
    document.getElementById("srvUser").value = s.username;
    document.getElementById("srvPwHint").textContent = "(留空则不修改)";
    document.getElementById("srvReleaseAt").value = toLocalDatetimeInput(s.release_at);
    setServerReleaseMode("rel");
    document.getElementById("srvReleaseBuffer").value = s.release_buffer_minutes ?? 10;
    const rh = Array.isArray(s.expiry_reminder_hours) ? s.expiry_reminder_hours : [24];
    _srvReminderHours = [...rh].sort((a, b) => b - a);
    const remEn = document.getElementById("srvReminderEnabled");
    if (remEn) remEn.checked = _srvReminderHours.length > 0;
    renderSrvReminderChips();
    toggleSrvReminderEnabled();
    document.getElementById("srvWorkDir").value = s.work_dir;
    populateProxySelect(s.proxy_id || "");
    const occEn = document.getElementById("srvOccEnabled");
    if (occEn) occEn.checked = s.occupancy_config ? s.occupancy_config.enabled !== false : true;
    document.getElementById("srvNotes").value = s.notes || "";
    setServerAuthType(s.auth_type || "password");
    const ownerRow = document.getElementById("srvOwnerRow");
    const groupsRow = document.getElementById("srvGroupsRow");
    const isAdmin = !!(state.user && state.user.role === "admin");
    if (ownerRow) {
      ownerRow.style.display = isAdmin ? "block" : "none";
      if (isAdmin) {
        if (!state.users || !state.users.length) state.users = await api("/api/users").catch(() => []);
        renderSearchSelect("srvOwnerSelect", {
          multiple: false,
          placeholder: "选择创建人...",
          options: [{ value: "", label: "未分配" }, ...(state.users || []).map((u) => ({ value: String(u.id), label: u.display_name || u.username, sub: u.username }))],
          value: s.owner_user_id ? String(s.owner_user_id) : "",
        });
      }
    }
    if (groupsRow) {
      groupsRow.style.display = isAdmin ? "block" : "none";
      if (isAdmin) {
        if (!state.resourceGroups) await loadResourceGroups();
        const assignedGids = (state.resourceGroups || []).filter((g) => (g.server_ids || []).includes(s.id)).map((g) => String(g.id));
        renderSearchSelect("srvGroupsSelect", {
          multiple: true,
          placeholder: "搜索并分配资源组...",
          options: (state.resourceGroups || []).map((g) => ({ value: String(g.id), label: g.name })),
          values: assignedGids,
        });
      }
    }
  } else {
    const ownerRow = document.getElementById("srvOwnerRow");
    if (ownerRow) ownerRow.style.display = "none";
    const groupsRow = document.getElementById("srvGroupsRow");
    const isAdmin = !!(state.user && state.user.role === "admin");
    if (groupsRow) {
      groupsRow.style.display = isAdmin ? "block" : "none";
      if (isAdmin) {
        if (!state.resourceGroups) await loadResourceGroups();
        renderSearchSelect("srvGroupsSelect", {
          multiple: true,
          placeholder: "搜索并分配资源组...",
          options: (state.resourceGroups || []).map((g) => ({ value: String(g.id), label: g.name })),
          values: [],
        });
      }
    }
    if (switchWrap) switchWrap.style.display = "block";
    setAddComputeTab("ssh");
    document.getElementById("serverModalTitle").textContent = "添加算力";
    document.getElementById("srvPwHint").textContent = "*";
    document.getElementById("srvReleaseBuffer").value = 10;
    _srvReminderHours = [24];
    const remEn = document.getElementById("srvReminderEnabled");
    if (remEn) remEn.checked = true;
    renderSrvReminderChips();
    toggleSrvReminderEnabled();
    setServerReleaseMode("rel");
    document.getElementById("colabOAuthCode").value = "";
    updateColabBindBtnState();
    populateProxySelect("");
    const occEn = document.getElementById("srvOccEnabled");
    if (occEn) occEn.checked = true;
    setServerAuthType("password");
  }
  openModal("serverModal");
}

async function submitServerForm(e) {
  e.preventDefault();
  await withFormSubmit(e.target, async () => {
    const sid = document.getElementById("srvId").value;
    const authType = document.getElementById("srvAuthType").value || "password";
    const releaseStr = document.getElementById("srvReleaseAt").value;
    const releaseTs = releaseStr ? Math.floor(new Date(releaseStr).getTime() / 1000) : null;

    const payload = {
      name: document.getElementById("srvName").value.trim(),
      host: document.getElementById("srvHost").value.trim(),
      port: Number(document.getElementById("srvPort").value || 22),
      username: document.getElementById("srvUser").value.trim(),
      auth_type: authType,
      work_dir: document.getElementById("srvWorkDir").value.trim() || "~/clusterpilot_tasks",
      release_buffer_minutes: Number(document.getElementById("srvReleaseBuffer").value || 10),
      expiry_reminder_hours: (document.getElementById("srvReminderEnabled") && document.getElementById("srvReminderEnabled").checked) ? [..._srvReminderHours] : [],
      notes: document.getElementById("srvNotes").value.trim(),
      occupancy_enabled: document.getElementById("srvOccEnabled") ? document.getElementById("srvOccEnabled").checked : true,
    };
    const ownerRow = document.getElementById("srvOwnerRow");
    if (sid && ownerRow && ownerRow.style.display !== "none" && state.user && state.user.role === "admin") {
      const ov = ssGetValues("srvOwnerSelect");
      payload.owner_user_id = ov ? Number(ov) : null;
    }
    const groupsRow = document.getElementById("srvGroupsRow");
    if (groupsRow && groupsRow.style.display !== "none" && state.user && state.user.role === "admin") {
      payload.group_ids = ssGetValues("srvGroupsSelect").map(Number).filter(Boolean);
    }
    const proxyVal = document.getElementById("srvProxyId").value;
    if (proxyVal) {
      payload.proxy_id = Number(proxyVal);
      payload.use_proxy = true;
    } else if (sid) {
      payload.clear_proxy = true;
    }
    if (releaseTs) {
      payload.release_at = releaseTs;
    } else if (sid) {
      payload.clear_release_at = true;
    }
    if (authType === "key") {
      const keyVal = document.getElementById("srvSshKey").value.trim();
      if (keyVal) payload.ssh_private_key = keyVal;
      const passVal = document.getElementById("srvSshPassphrase").value;
      if (passVal) payload.ssh_key_passphrase = passVal;
    } else {
      const pw = document.getElementById("srvPass").value;
      if (pw) payload.password = pw;
    }

    try {
      if (sid) {
        await api(`/api/servers/${sid}/update`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("客机配置已更新", "success");
      } else {
        await api("/api/servers", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("客机添加成功，正在探测状态...", "success");
      }
      closeModal("serverModal");
      await fetchStateViaHttp();
    } catch (err) {
      toast(`保存失败: ${err.message}`, "error");
    }
  });
}

async function testServer(id) {
  try {
    toast("正在测试 SSH 连接...");
    const res = await api(`/api/servers/${id}/test`, { method: "POST" });
    toast(res.message, res.ok ? "success" : "error");
  } catch (err) {
    toast(`测试失败: ${err.message}`, "error");
  }
}

async function deleteServer(id, name) {
  if (!(await confirmAction({ title: "确认删除客机", message: `确定删除客机「${name}」吗？`, confirmText: "确认删除", danger: true }))) return;
  try {
    await api(`/api/servers/${id}/delete`, { method: "POST" });
    toast("客机已删除", "success");
    fetchStateViaHttp();
  } catch (err) {
    toast(`删除失败: ${err.message}`, "error");
  }
}

/* ---------------- Task CRUD & Control (Redesigned Modal) ---------------- */
function setTaskAssignMode(mode) {
  document.getElementById("taskAssignMode").value = mode;
  document.getElementById("segAutoBtn").classList.toggle("active", mode === "auto");
  document.getElementById("segManualBtn").classList.toggle("active", mode === "manual");
  const colabBtn = document.getElementById("segColabBtn");
  if (colabBtn) colabBtn.classList.toggle("active", mode === "colab");
  document.getElementById("taskServerGroup").style.display = mode === "manual" ? "flex" : "none";
  const colabGroup = document.getElementById("taskColabGroup");
  if (colabGroup) colabGroup.style.display = mode === "colab" ? "block" : "none";
  document.querySelectorAll("#taskModal .local-quota-field").forEach((el) => {
    el.style.display = mode === "colab" ? "none" : "flex";
  });
  document.querySelectorAll("#taskModal .colab-quota-field").forEach((el) => {
    el.style.display = mode === "colab" ? "flex" : "none";
  });
  if (mode === "colab" && (!state.colabAccounts || !state.colabAccounts.length)) {
    loadColabAccounts();
  }
}

function handleTaskFileSelect(existingName = "") {
  const inp = document.getElementById("taskFile");
  const meta = document.getElementById("taskFileMeta");
  const clr = document.getElementById("taskFileClearBtn");
  const file = inp.files && inp.files[0];
  if (file) {
    const kb = (file.size / 1024).toFixed(1);
    meta.innerHTML = `已选择: <strong>${esc(file.name)}</strong> (${kb} KB)`;
    clr.style.display = "inline-flex";
  } else if (existingName) {
    meta.innerHTML = `当前已绑定代码包: <strong>${esc(existingName)}</strong>（重新选择可覆盖）`;
    clr.style.display = "none";
  } else {
    meta.textContent = "未选择文件（仅执行远程命令，或点击/拖拽上传代码包）";
    clr.style.display = "none";
  }
}

function clearTaskFile(ev) {
  if (ev) ev.stopPropagation();
  document.getElementById("taskFile").value = "";
  handleTaskFileSelect();
}

(function initTaskDropzone() {
  const dz = document.getElementById("taskDropzone");
  const inp = document.getElementById("taskFile");
  if (!dz || !inp) return;
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      inp.files = e.dataTransfer.files;
      handleTaskFileSelect();
    }
  });
})();

function parseBulkEnvText(raw) {
  const text = (raw || "").trim();
  if (!text) return {};
  // 1. Try JSON object first
  if (text.startsWith("{") && text.endsWith("}")) {
    try {
      const parsed = JSON.parse(text);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const out = {};
        for (const [k, v] of Object.entries(parsed)) {
          const cleanK = String(k || "").trim();
          if (cleanK) out[cleanK] = v === null || v === undefined ? "" : String(v);
        }
        return out;
      }
    } catch {}
  }
  // 2. Parse .env / export KEY=VALUE lines
  const out = {};
  for (const rawLine of text.split(/\r?\n/)) {
    let line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    if (/^export\s+/i.test(line)) line = line.replace(/^export\s+/i, "").trim();
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) continue;
    const key = line.slice(0, eqIdx).trim();
    let val = line.slice(eqIdx + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    }
    if (key) out[key] = val;
  }
  return out;
}

function toggleTaskEnvBulk(forceOpen) {
  const box = document.getElementById("taskEnvBulkBox");
  const inp = document.getElementById("taskEnvBulkInput");
  if (!box) return;
  const show = typeof forceOpen === "boolean" ? forceOpen : box.style.display === "none";
  box.style.display = show ? "block" : "none";
  if (show && inp) {
    if (!inp.value.trim()) {
      const cur = readTaskEnvRows();
      const lines = Object.entries(cur).map(([k, v]) => `${k}=${v}`);
      if (lines.length) inp.value = lines.join("\n");
    }
    inp.focus();
  }
}

function applyTaskEnvBulk(replaceAll) {
  const inp = document.getElementById("taskEnvBulkInput");
  if (!inp) return;
  const parsed = parseBulkEnvText(inp.value);
  const count = Object.keys(parsed).length;
  if (!count) {
    toast("未识别到有效的环境变量（请使用 KEY=VALUE 或 JSON 格式）", "error");
    return;
  }
  const merged = replaceAll ? parsed : { ...readTaskEnvRows(), ...parsed };
  renderTaskEnvRows(merged);
  inp.value = "";
  toggleTaskEnvBulk(false);
  toast(`已${replaceAll ? "覆盖填入" : "合并导入"} ${count} 条环境变量`, "success");
}

function addTaskEnvRow(key = "", val = "") {
  const list = document.getElementById("taskEnvKvList");
  const row = document.createElement("div");
  row.className = "kv-row";
  row.innerHTML = `
    <input type="text" class="mono kv-key" placeholder="变量名，如 WANDB_MODE" value="${esc(key)}" />
    <input type="text" class="mono kv-val" placeholder="变量值，如 offline" value="${esc(val)}" />
    <button type="button" class="btn btn-xs btn-danger" onclick="this.parentElement.remove()">删除</button>
  `;
  // Smart paste: pasting multi-line .env or JSON into a key field auto-expands into rows
  const keyInp = row.querySelector(".kv-key");
  keyInp.addEventListener("paste", (ev) => {
    const pasted = (ev.clipboardData || window.clipboardData).getData("text") || "";
    if (pasted.includes("\n") || (pasted.trim().startsWith("{") && pasted.trim().endsWith("}"))) {
      const parsed = parseBulkEnvText(pasted);
      const keys = Object.keys(parsed);
      if (keys.length > 0) {
        ev.preventDefault();
        const merged = { ...readTaskEnvRows(), ...parsed };
        renderTaskEnvRows(merged);
        toast(`已自动解析并导入 ${keys.length} 条环境变量`, "success");
      }
    }
  });
  list.appendChild(row);
}

function renderTaskEnvRows(envObj) {
  const list = document.getElementById("taskEnvKvList");
  list.innerHTML = "";
  const entries = Object.entries(envObj || {});
  if (!entries.length) {
    addTaskEnvRow("PYTHONUNBUFFERED", "1");
    return;
  }
  for (const [k, v] of entries) {
    addTaskEnvRow(k, String(v));
  }
}

function readTaskEnvRows() {
  const env = {};
  document.querySelectorAll("#taskEnvKvList .kv-row").forEach((row) => {
    const k = row.querySelector(".kv-key").value.trim();
    const v = row.querySelector(".kv-val").value;
    if (k) env[k] = v;
  });
  return env;
}

function populateServerSelect(selectedId = null) {
  const sel = document.getElementById("taskServerId");
  sel.innerHTML = state.servers.length
    ? state.servers
        .map((s) => {
          const remTxt = s.release_at ? (s.is_expired ? "已到期" : `剩${fmtDuration(s.remaining_seconds)}`) : "无期限";
          return `<option value="${s.id}" ${Number(selectedId) === s.id ? "selected" : ""}>${esc(s.name)} (${statusLabel(s.status)} · ${remTxt})</option>`;
        })
        .join("")
    : `<option value="">请先添加客机</option>`;
}

function openTaskModal(taskId = null) {
  document.getElementById("taskForm").reset();
  document.getElementById("taskId").value = taskId || "";
  const bulkInp = document.getElementById("taskEnvBulkInput");
  if (bulkInp) bulkInp.value = "";
  toggleTaskEnvBulk(false);
  populateServerSelect();
  if (!state.colabAccounts) loadColabAccounts();
  else populateTaskColabAccounts();

  if (taskId) {
    const t = state.tasks.find((x) => x.id === taskId);
    if (!t) return;
    document.getElementById("taskModalTitle").textContent = `编辑训练任务 #${t.id}`;
    document.getElementById("taskName").value = t.name;
    document.getElementById("taskCommand").value = t.command;
    setTaskAssignMode(t.assign_mode || "auto");
    populateServerSelect(t.server_id);
    if (document.getElementById("taskColabAccountId")) {
      populateTaskColabAccounts(t.colab_account_id || "");
      populateTaskColabAccelerators(t.colab_accelerator || "AUTO");
      document.getElementById("taskColabHighMem").checked = !!t.colab_high_mem;
      document.getElementById("taskColabAutoStop").value = t.colab_auto_stop_minutes ?? 2;
    }
    document.getElementById("taskEstMin").value = t.estimated_duration_minutes ?? 60;
    document.getElementById("taskGpuCount").value = t.gpu_count;
    document.getElementById("taskMinGpuMem").value = t.min_gpu_mem_mb;
    document.getElementById("taskGpuIndices").value = t.gpu_indices || "";
    document.getElementById("taskCpuCores").value = t.cpu_cores;
    document.getElementById("taskPriority").value = t.priority;
    renderTaskEnvRows(t.env_vars || {});
    document.getElementById("taskNotes").value = t.notes || "";
    handleTaskFileSelect(t.upload_filename || "");
    const canRelaunch = ["completed", "failed", "stopped", "pending"].includes(t.status);
    document.getElementById("taskAutoStartGroup").style.display = canRelaunch ? "inline-flex" : "none";
    document.getElementById("taskAutoStart").checked = false;
    const lbl = document.getElementById("taskAutoStartLabel");
    if (lbl) lbl.textContent = "保存后重启";
  } else {
    document.getElementById("taskModalTitle").textContent = "新建训练任务";
    setTaskAssignMode("auto");
    document.getElementById("taskEstMin").value = 60;
    renderTaskEnvRows({});
    handleTaskFileSelect("");
    document.getElementById("taskAutoStartGroup").style.display = "inline-flex";
    document.getElementById("taskAutoStart").checked = true;
    const lbl = document.getElementById("taskAutoStartLabel");
    if (lbl) lbl.textContent = "立即启动";
  }
  syncTaskCommandHighlight();
  openModal("taskModal");
}

async function submitTaskForm(e) {
  e.preventDefault();
  await withFormSubmit(e.target, async () => {
    const tid = document.getElementById("taskId").value;
    const assignMode = document.getElementById("taskAssignMode").value;
    const serverIdVal = assignMode === "manual" ? document.getElementById("taskServerId").value : "";
    const envObj = readTaskEnvRows();

    const fileInput = document.getElementById("taskFile");
    const file = fileInput.files && fileInput.files[0];

    try {
      if (tid) {
        await api(`/api/tasks/${tid}/update`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: document.getElementById("taskName").value.trim(),
            command: document.getElementById("taskCommand").value.trim(),
            assign_mode: assignMode,
            server_id: serverIdVal ? Number(serverIdVal) : null,
            colab_account_id: assignMode === "colab" && document.getElementById("taskColabAccountId").value ? Number(document.getElementById("taskColabAccountId").value) : null,
            colab_accelerator: assignMode === "colab" ? (document.getElementById("taskColabAccel").value || "T4") : "",
            colab_high_mem: assignMode === "colab" ? document.getElementById("taskColabHighMem").checked : false,
            colab_auto_stop_minutes: assignMode === "colab" ? Number(document.getElementById("taskColabAutoStop").value || 2) : 2,
            estimated_duration_minutes: Number(document.getElementById("taskEstMin").value || 0),
            gpu_count: Number(document.getElementById("taskGpuCount").value || 0),
            min_gpu_mem_mb: Number(document.getElementById("taskMinGpuMem").value || 0),
            gpu_indices: document.getElementById("taskGpuIndices").value.trim(),
            cpu_cores: Number(document.getElementById("taskCpuCores").value || 1),
            priority: Number(document.getElementById("taskPriority").value || 5),
            env_vars: envObj,
            notes: document.getElementById("taskNotes").value.trim(),
          }),
        });
        if (file) {
          const fd = new FormData();
          fd.append("file", file);
          await api(`/api/tasks/${tid}/file`, { method: "POST", body: fd });
        }
        const relaunch = document.getElementById("taskAutoStartGroup").style.display !== "none"
          && document.getElementById("taskAutoStart").checked;
        if (relaunch) {
          const res = await api(`/api/tasks/${tid}/control`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action: "restart" }),
          });
          toast(res.message || "任务已更新并重新启动", "success");
        } else {
          toast("任务已更新", "success");
        }
      } else {
        const fd = new FormData();
        fd.append("name", document.getElementById("taskName").value.trim());
        fd.append("command", document.getElementById("taskCommand").value.trim());
        fd.append("assign_mode", assignMode);
        if (serverIdVal) fd.append("server_id", serverIdVal);
        if (assignMode === "colab") {
          const cAcc = document.getElementById("taskColabAccountId").value;
          if (cAcc) fd.append("colab_account_id", cAcc);
          fd.append("colab_accelerator", document.getElementById("taskColabAccel").value || "T4");
          fd.append("colab_high_mem", document.getElementById("taskColabHighMem").checked ? "true" : "false");
          fd.append("colab_auto_stop_minutes", document.getElementById("taskColabAutoStop").value || "2");
        }
        fd.append("estimated_duration_minutes", document.getElementById("taskEstMin").value || "60");
        fd.append("gpu_count", document.getElementById("taskGpuCount").value || "1");
        fd.append("min_gpu_mem_mb", document.getElementById("taskMinGpuMem").value || "0");
        fd.append("gpu_indices", document.getElementById("taskGpuIndices").value.trim());
        fd.append("cpu_cores", document.getElementById("taskCpuCores").value || "1");
        fd.append("priority", document.getElementById("taskPriority").value || "5");
        fd.append("env_vars_json", JSON.stringify(envObj));
        fd.append("notes", document.getElementById("taskNotes").value.trim());
        fd.append("auto_start", document.getElementById("taskAutoStart").checked ? "true" : "false");
        if (file) fd.append("file", file);

        const createdTask = await api("/api/tasks/upload", { method: "POST", body: fd });
        if (createdTask && Array.isArray(createdTask.warnings) && createdTask.warnings.length) {
          toast(`任务已创建，注意：${createdTask.warnings.join("；")}`, "error");
        } else {
          toast("任务创建成功", "success");
        }
      }
      closeModal("taskModal");
      fetchStateViaHttp();
    } catch (err) {
      toast(`提交失败: ${err.message}`, "error");
    }
  });
}

async function controlTask(id, action) {
  const t = state.tasks.find((x) => x.id === id);
  const label = t ? `#${t.id} ${t.name}` : `#${id}`;
  if (action === "pause") {
    const ok = await confirmAction({
      title: "确认暂停任务",
      message: `确定暂停训练任务「${label}」吗？任务进程将挂起（SIGSTOP），显存不会被释放。`,
      confirmText: "确认暂停",
      danger: false,
    });
    if (!ok) return;
  } else if (action === "stop") {
    const ok = await confirmAction({
      title: "确认停止任务",
      message: `确定停止训练任务「${label}」吗？进程将被终止并释放 GPU/CPU 资源，未保存的训练进度可能丢失。`,
      confirmText: "确认停止",
      danger: true,
    });
    if (!ok) return;
  } else if (action === "restart") {
    const ok = await confirmAction({
      title: "确认重启任务",
      message: `确定重启训练任务「${label}」吗？当前进程将被终止并重新加入调度队列。`,
      confirmText: "确认重启",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    const res = await api(`/api/tasks/${id}/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
    toast(res.message, "success");
  } catch (err) {
    toast(`操作失败: ${err.message}`, "error");
  }
}

async function deleteTask(id, name) {
  const ok = await confirmAction({
    title: "确认删除任务",
    message: `确定删除训练任务「#${id} ${name}」吗？（运行中的任务会被立即停止，任务记录将无法恢复）`,
    confirmText: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/tasks/${id}/delete`, { method: "POST" });
    toast("任务已删除", "success");
    fetchStateViaHttp();
  } catch (err) {
    toast(`删除失败: ${err.message}`, "error");
  }
}

function setLogLiveIndicator(visible, active) {
  const btn = document.getElementById("logModalLiveBtn");
  if (!btn) return;
  if (!visible) {
    btn.style.display = "none";
    return;
  }
  btn.style.display = "inline-flex";
  btn.classList.toggle("paused", !active);
  btn.innerHTML = active
    ? `<span class="log-live-dot"></span><span>实时跟踪中</span>`
    : `<span class="log-live-dot"></span><span>已暂停跟踪</span>`;
  btn.title = active ? "点击暂停实时刷新" : "点击恢复实时刷新";
}

function toggleLogLiveFollow() {
  state.logLivePaused = !state.logLivePaused;
  setLogLiveIndicator(true, !state.logLivePaused);
  if (!state.logLivePaused && typeof state.logLivePullFn === "function") {
    state.logLivePullFn();
  }
}

async function openTaskLogs(taskId) {
  stopLogPollTimer();
  state.logLivePaused = false;
  const pre = document.getElementById("logModalContent");
  const renderMeta = () => {
    const t = state.tasks.find((x) => x.id === taskId);
    document.getElementById("logModalTitle").textContent = t ? `任务输出与日志 - #${t.id} ${t.name}` : `任务 #${taskId}`;
    const ru = (t && t.resource_usage) || {};
    const isLive = Boolean(t && ["running", "paused", "uploading", "queued"].includes(t.status));
    document.getElementById("logModalMeta").innerHTML = t
      ? `<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;font-size:12px;">
          ${badgeHtml(t.status)}
          <span>提交人: <strong>${esc(t.created_by_display_name || t.created_by_username || "-")}</strong></span>
          <span>客机: <strong>${esc(t.server_name || "-")}</strong></span>
          <span>GPU: <strong class="mono">${esc(t.allocated_gpus || "CPU")}</strong></span>
          ${t.remote_dir ? `<span>输出目录: <strong class="mono">${esc(t.remote_dir)}</strong></span>` : ""}
          ${t.exit_code !== null && t.exit_code !== undefined ? `<span>退出码: <strong class="mono">${t.exit_code}</strong></span>` : ""}
          ${["running", "paused"].includes(t.status) ? `<span>CPU: <strong>${ru.cpu_percent ?? 0}%</strong> · 内存: <strong>${ru.rss_mb ?? 0}MB</strong> · 显存: <strong>${ru.gpu_mem_mb ?? 0}MB</strong></span>` : ""}
        </div>`
      : "";
    setLogLiveIndicator(isLive, !state.logLivePaused);
    return isLive;
  };

  renderMeta();
  pre.textContent = "加载中...";
  openModal("logModal");

  const pull = async (forceBottom) => {
    const nearBottom = forceBottom || (pre.scrollHeight - pre.scrollTop - pre.clientHeight < 60);
    try {
      const res = await api(`/api/tasks/${taskId}/logs?lines=300`);
      pre.textContent = res.logs || "(暂无输出)";
      if (nearBottom) pre.scrollTop = pre.scrollHeight;
    } catch (err) {
      if (forceBottom) pre.textContent = `获取失败: ${err.message}`;
    }
  };
  state.logLivePullFn = () => pull(true);

  const isLiveNow = renderMeta();
  await pull(true);
  if (isLiveNow) {
    state.logPollTimer = setInterval(async () => {
      if (!document.getElementById("logModal").classList.contains("open")) {
        stopLogPollTimer();
        return;
      }
      const stillLive = renderMeta();
      if (!state.logLivePaused) {
        await pull(false);
      }
      if (!stillLive) stopLogPollTimer();
    }, 2500);
  }
}

/* ---------------- Shell Command Syntax Highlighting ---------------- */
const SH_KEYWORDS = new Set([
  "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while", "until",
  "case", "esac", "function", "select", "return", "exit", "break", "continue",
  "local", "export", "unset", "readonly", "set", "exec", "eval", "trap", "shift", "source",
]);

const SH_COMMANDS = new Set([
  "bash", "sh", "zsh", "python", "python3", "pip", "pip3", "uv", "conda", "mamba",
  "torchrun", "accelerate", "deepspeed", "vllm", "sglang", "mpirun", "srun", "nvidia-smi",
  "cd", "echo", "printf", "test", "flock", "sleep", "mkdir", "rm", "cp", "mv", "ln", "touch",
  "cat", "grep", "egrep", "awk", "sed", "chmod", "chown", "find", "xargs", "tar", "gzip",
  "gunzip", "unzip", "base64", "curl", "wget", "git", "nohup", "timeout", "env", "kill",
  "pkill", "ps", "ls", "head", "tail", "wc", "sort", "uniq", "tee", "date", "true", "false",
]);

function highlightDoubleQuoted(str) {
  let out = "";
  let i = 0;
  const n = str.length;
  while (i < n) {
    const ch = str[i];
    if (ch === "\\" && i + 1 < n) {
      out += `<span class="sh-punct">${esc(str.slice(i, i + 2))}</span>`;
      i += 2;
      continue;
    }
    if (ch === "$") {
      const m = str.slice(i).match(/^\$(?:\{[^}\n]*\}|[A-Za-z_][A-Za-z0-9_]*|[0-9?*#@!$-])/);
      if (m) {
        out += `<span class="sh-var">${esc(m[0])}</span>`;
        i += m[0].length;
        continue;
      }
    }
    let j = i + 1;
    while (j < n && str[j] !== "\\" && str[j] !== "$") j++;
    out += `<span class="sh-str">${esc(str.slice(i, j))}</span>`;
    i = j;
  }
  return out;
}

function highlightShellLine(line) {
  let out = "";
  let i = 0;
  const n = line.length;
  let expectCmd = true;

  while (i < n) {
    const ch = line[i];

    // Whitespace
    if (ch === " " || ch === "\t") {
      let j = i + 1;
      while (j < n && (line[j] === " " || line[j] === "\t")) j++;
      out += line.slice(i, j);
      i = j;
      continue;
    }

    // Comment (# at start or after whitespace)
    if (ch === "#" && (i === 0 || /\s/.test(line[i - 1]))) {
      out += `<span class="sh-comment">${esc(line.slice(i))}</span>`;
      break;
    }

    // Double-quoted string on this line
    if (ch === '"') {
      let j = i + 1;
      let closed = false;
      while (j < n) {
        if (line[j] === "\\" && j + 1 < n) { j += 2; continue; }
        if (line[j] === '"') { j++; closed = true; break; }
        j++;
      }
      if (closed) {
        out += highlightDoubleQuoted(line.slice(i, j));
        i = j;
        expectCmd = false;
        continue;
      }
      out += `<span class="sh-punct">&quot;</span>`;
      i++;
      continue;
    }

    // Single-quoted string (if closed on same line, highlight as string; if unclosed like `bash -c '...`, color only quote so inner script stays highlighted)
    if (ch === "'") {
      const end = line.indexOf("'", i + 1);
      if (end !== -1) {
        out += `<span class="sh-str">${esc(line.slice(i, end + 1))}</span>`;
        i = end + 1;
        expectCmd = false;
        continue;
      }
      out += `<span class="sh-punct">&#39;</span>`;
      i++;
      expectCmd = true;
      continue;
    }

    // Operators & redirections
    const opMatch = line.slice(i).match(/^(?:&&|\|\||;;|[0-9]*>>?|[0-9]*>&[0-9-]+|<<-?|[|;&{}()<>]|\\$)/);
    if (opMatch) {
      const tok = opMatch[0];
      out += `<span class="sh-op">${esc(tok)}</span>`;
      i += tok.length;
      if (tok === "&&" || tok === "||" || tok === "|" || tok === ";" || tok === "{" || tok === "(") {
        expectCmd = true;
      }
      continue;
    }

    // Command substitution $( or variable $VAR / ${VAR}
    if (ch === "$") {
      if (line[i + 1] === "(") {
        out += `<span class="sh-var">$(</span>`;
        i += 2;
        expectCmd = true;
        continue;
      }
      const varMatch = line.slice(i).match(/^\$(?:\{[^}\n]*\}|[A-Za-z_][A-Za-z0-9_]*|[0-9?*#@!$-])/);
      if (varMatch) {
        out += `<span class="sh-var">${esc(varMatch[0])}</span>`;
        i += varMatch[0].length;
        expectCmd = false;
        continue;
      }
    }

    // Variable assignment: VAR=
    const assignMatch = line.slice(i).match(/^([A-Za-z_][A-Za-z0-9_]*)(=)/);
    if (assignMatch && (i === 0 || /[\s;(]/.test(line[i - 1]))) {
      out += `<span class="sh-assign">${esc(assignMatch[1])}</span><span class="sh-op">=</span>`;
      i += assignMatch[0].length;
      continue;
    }

    // CLI flags: --flag or -f (optionally followed by =value)
    if (ch === "-" && (i === 0 || /[\s(]/.test(line[i - 1]))) {
      const flagMatch = line.slice(i).match(/^--?[A-Za-z0-9][A-Za-z0-9_.-]*/);
      if (flagMatch) {
        out += `<span class="sh-flag">${esc(flagMatch[0])}</span>`;
        i += flagMatch[0].length;
        expectCmd = false;
        continue;
      }
    }

    // Standalone numbers or brace ranges like {1..20}
    const numMatch = line.slice(i).match(/^(?:\d+(?:\.\.\d+)?)(?=$|[\s;|&)}])/);
    if (numMatch && (i === 0 || /[\s=({]/.test(line[i - 1]))) {
      out += `<span class="sh-num">${esc(numMatch[0])}</span>`;
      i += numMatch[0].length;
      expectCmd = false;
      continue;
    }

    // Regular word token
    let j = i;
    while (j < n && !/[\s"'|;&{}()<>#]/.test(line[j])) {
      if (line[j] === "$" && j > i) break;
      j++;
    }
    if (j === i) {
      out += esc(line[i]);
      i++;
      continue;
    }
    const word = line.slice(i, j);
    if (SH_KEYWORDS.has(word)) {
      out += `<span class="sh-kw">${esc(word)}</span>`;
      expectCmd = word === "then" || word === "do" || word === "else" || word === "elif" || word === "if";
    } else if (expectCmd || SH_COMMANDS.has(word)) {
      out += `<span class="sh-cmd">${esc(word)}</span>`;
      expectCmd = false;
    } else {
      out += esc(word);
      expectCmd = false;
    }
    i = j;
  }

  return out;
}

function highlightShellCommand(code) {
  if (!code) return "";
  const lines = String(code).split("\n");
  let html = lines.map(highlightShellLine).join("\n");
  if (code.endsWith("\n")) html += "\u200b";
  return html;
}

function syncTaskCommandHighlight() {
  const ta = document.getElementById("taskCommand");
  const pre = document.getElementById("taskCommandHighlight");
  if (!ta || !pre) return;
  pre.innerHTML = highlightShellCommand(ta.value);
  pre.scrollTop = ta.scrollTop;
  pre.scrollLeft = ta.scrollLeft;
}

function initTaskCommandEditor() {
  const ta = document.getElementById("taskCommand");
  const pre = document.getElementById("taskCommandHighlight");
  if (!ta || !pre || ta.dataset.hlBound) return;
  ta.dataset.hlBound = "1";
  ta.addEventListener("input", syncTaskCommandHighlight);
  ta.addEventListener("scroll", () => {
    pre.scrollTop = ta.scrollTop;
    pre.scrollLeft = ta.scrollLeft;
  });
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Tab") {
      e.preventDefault();
      const start = ta.selectionStart;
      const end = ta.selectionEnd;
      ta.value = ta.value.substring(0, start) + "  " + ta.value.substring(end);
      ta.selectionStart = ta.selectionEnd = start + 2;
      syncTaskCommandHighlight();
    }
  });
  syncTaskCommandHighlight();
}

/* ---------------- Google Colab Multi-Account & Provisioning ---------------- */
async function loadColabAccounts() {
  try {
    const res = await api("/api/colab/accounts");
    state.colabAccounts = res.accounts || [];
  } catch {
    state.colabAccounts = [];
  }
  renderColabModalContent();
}

const COLAB_ACCEL_LABELS = {
  B200: "NVIDIA B200",
  H200: "NVIDIA H200",
  H100: "NVIDIA H100 (80GB)",
  A100: "NVIDIA A100 (40GB)",
  L40S: "NVIDIA L40S (48GB)",
  L4: "NVIDIA L4 (24GB)",
  G4: "NVIDIA G4",
  T4: "NVIDIA T4 (16GB)",
  V6E1: "Google TPU v6e-1",
  V5E1: "Google TPU v5e-1",
  V28: "Google TPU v2-8",
};

function populateTaskColabAccelerators(selectedAccel = null) {
  const sel = document.getElementById("taskColabAccel");
  if (!sel) return;
  const currentVal = selectedAccel !== null ? String(selectedAccel) : (sel.value || "AUTO");
  const accSel = document.getElementById("taskColabAccountId");
  const chosenAccId = accSel ? accSel.value : "";
  const accounts = filterResourcesByScopes(state.colabAccounts || [], state.serversScopes || [], "colab");
  const targetAccounts = chosenAccId
    ? accounts.filter((a) => String(a.id) === String(chosenAccId))
    : accounts;

  const gpuSet = [];
  const tpuSet = [];
  for (const a of targetAccounts) {
    for (const g of (a.eligible_gpus || [])) {
      const code = String(g || "").toUpperCase().trim();
      if (code && !gpuSet.includes(code)) gpuSet.push(code);
    }
    for (const t of (a.eligible_tpus || [])) {
      const code = String(t || "").toUpperCase().trim();
      if (code && !tpuSet.includes(code)) tpuSet.push(code);
    }
  }
  const gpus = gpuSet.length ? gpuSet : ["H100", "A100", "L4", "G4", "T4"];
  const tpus = tpuSet.length ? tpuSet : ["V6E1", "V5E1"];

  const opts = [
    `<option value="AUTO">自动择优降级 (${esc(gpus.join(" → "))})</option>`,
    ...gpus.map((g) => `<option value="${esc(g)}">${esc(COLAB_ACCEL_LABELS[g] || `NVIDIA ${g}`)}</option>`),
    ...tpus.map((t) => `<option value="${esc(t)}">${esc(COLAB_ACCEL_LABELS[t] || `Google TPU ${t}`)}</option>`),
    `<option value="NONE">纯 CPU 实例</option>`,
  ];
  const known = new Set(["AUTO", "NONE", ...gpus, ...tpus]);
  if (currentVal && !known.has(currentVal)) {
    opts.splice(1, 0, `<option value="${esc(currentVal)}">${esc(COLAB_ACCEL_LABELS[currentVal] || currentVal)}</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = currentVal || "AUTO";
}

function populateTaskColabAccounts(selectedId = "") {
  const sel = document.getElementById("taskColabAccountId");
  if (!sel) return;
  const allAccounts = state.colabAccounts || [];
  const accounts = filterResourcesByScopes(allAccounts, state.serversScopes || [], "colab");
  sel.innerHTML =
    `<option value="">自动择优（按余额最高账号）</option>` +
    accounts
      .map((a) => `<option value="${a.id}" ${String(selectedId) === String(a.id) ? "selected" : ""}>${esc(a.email)} (剩 ${Number(a.current_balance || 0).toFixed(1)} CU)</option>`)
      .join("");
  populateTaskColabAccelerators();
}

function _formatBytesShort(bytes) {
  const b = Number(bytes || 0);
  if (b >= 1024 * 1024 * 1024) return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (b >= 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${b} B`;
}

function openServerUploadModal(serverId, ev) {
  if (ev) ev.stopPropagation();
  const srv = (state.servers || []).find((s) => s.id === serverId);
  if (!srv) return;
  state.serverUploadFiles = [];
  document.getElementById("serverUploadId").value = String(srv.id);
  document.getElementById("serverUploadTitle").textContent = `上传文件 - ${srv.name}`;
  document.getElementById("serverUploadDir").value = srv.work_dir || "~/clusterpilot_tasks";
  const fileInput = document.getElementById("serverUploadFiles");
  if (fileInput) fileInput.value = "";
  const fill = document.getElementById("serverUploadProgressFill");
  if (fill) fill.style.width = "0%";
  const statusEl = document.getElementById("serverUploadStatus");
  statusEl.textContent = "";
  statusEl.style.color = "var(--text-muted)";
  const btn = document.getElementById("serverUploadSubmitBtn");
  btn.disabled = false;
  btn.textContent = "开始上传";
  renderServerUploadFileList();
  openModal("serverUploadModal");
}

function _appendServerUploadFiles(fileList) {
  const incoming = Array.from(fileList || []);
  if (!incoming.length) return;
  if (!Array.isArray(state.serverUploadFiles)) state.serverUploadFiles = [];
  for (const f of incoming) {
    const dup = state.serverUploadFiles.find((x) => x.name === f.name && x.size === f.size);
    if (!dup) state.serverUploadFiles.push(f);
  }
  renderServerUploadFileList();
}

function handleServerUploadFileInput(input) {
  _appendServerUploadFiles(input && input.files);
  if (input) input.value = "";
}

function handleServerUploadDrag(ev, active) {
  ev.preventDefault();
  ev.stopPropagation();
  const dz = document.getElementById("serverUploadDropzone");
  if (dz) dz.classList.toggle("dragover", !!active);
}

function handleServerUploadDrop(ev) {
  ev.preventDefault();
  ev.stopPropagation();
  const dz = document.getElementById("serverUploadDropzone");
  if (dz) dz.classList.remove("dragover");
  if (ev.dataTransfer && ev.dataTransfer.files) {
    _appendServerUploadFiles(ev.dataTransfer.files);
  }
}

function removeServerUploadFile(idx) {
  if (!Array.isArray(state.serverUploadFiles)) return;
  state.serverUploadFiles.splice(idx, 1);
  renderServerUploadFileList();
}

function renderServerUploadFileList() {
  const files = state.serverUploadFiles || [];
  const infoEl = document.getElementById("serverUploadSelectionInfo");
  const listEl = document.getElementById("serverUploadFileList");
  if (!files.length) {
    if (infoEl) infoEl.textContent = "支持同时上传多个文件";
    if (listEl) listEl.innerHTML = `<div class="upload-file-empty">暂未选择文件</div>`;
    return;
  }
  const totalBytes = files.reduce((acc, f) => acc + (f.size || 0), 0);
  if (infoEl) infoEl.textContent = `已选 ${files.length} 个文件，共 ${_formatBytesShort(totalBytes)}`;
  if (listEl) {
    listEl.innerHTML = files
      .map(
        (f, i) => `
      <div class="upload-file-item">
        <span class="upload-file-name mono" title="${esc(f.name)}">${esc(f.name)}</span>
        <span class="upload-file-size mono">${_formatBytesShort(f.size)}</span>
        <button type="button" class="upload-file-rm" onclick="removeServerUploadFile(${i})" title="移除">&times;</button>
      </div>`
      )
      .join("");
  }
}

async function submitServerUpload(ev) {
  ev.preventDefault();
  const serverId = Number(document.getElementById("serverUploadId").value);
  const remoteDir = (document.getElementById("serverUploadDir").value || "").trim();
  const files = state.serverUploadFiles || [];
  if (!files.length) {
    toast("请先选择要上传的文件", "error");
    return;
  }
  const btn = document.getElementById("serverUploadSubmitBtn");
  const statusEl = document.getElementById("serverUploadStatus");
  const fill = document.getElementById("serverUploadProgressFill");
  btn.disabled = true;
  btn.textContent = "上传中...";
  statusEl.style.color = "#93c5fd";
  statusEl.textContent = "正在传输到平台...";
  if (fill) fill.style.width = "5%";

  const fd = new FormData();
  fd.append("remote_dir", remoteDir);
  for (const f of files) {
    fd.append("files", f, f.name);
  }

  try {
    const res = await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `${BASE_PATH}/api/servers/${serverId}/upload`);
      const tok = localStorage.getItem("cp_token");
      if (tok) xhr.setRequestHeader("Authorization", `Bearer ${tok}`);
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) {
          const pct = Math.min(100, Math.round((e.loaded / e.total) * 100));
          if (fill) fill.style.width = `${Math.max(5, Math.round(pct * 0.85))}%`;
          statusEl.textContent = pct < 100 ? `正在上传 ${pct}%...` : "已传至平台，正在写入客机...";
        }
      };
      xhr.onload = () => {
        let data = null;
        try { data = JSON.parse(xhr.responseText || "{}"); } catch {}
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(data || { ok: true });
        } else {
          reject(new Error((data && (data.detail || data.error)) || `HTTP ${xhr.status}`));
        }
      };
      xhr.onerror = () => reject(new Error("网络错误"));
      xhr.send(fd);
    });
    if (fill) fill.style.width = "100%";
    const cnt = (res.files || []).length;
    statusEl.style.color = "#34d399";
    statusEl.textContent = `已上传 ${cnt} 个文件至 ${res.remote_dir || remoteDir}`;
    toast(`已上传 ${cnt} 个文件到客机`, "success");
    closeModal("serverUploadModal");
  } catch (err) {
    if (fill) fill.style.width = "0%";
    statusEl.style.color = "#f87171";
    statusEl.textContent = `上传失败: ${err.message}`;
    toast(`上传失败: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "开始上传";
  }
}

function toggleColabAccountRow(accountId) {
  if (!state.expandedColabAccounts) state.expandedColabAccounts = new Set();
  if (state.expandedColabAccounts.has(accountId)) {
    state.expandedColabAccounts.delete(accountId);
  } else {
    state.expandedColabAccounts.add(accountId);
  }
  renderColabModalContent();
}

function renderColabModalContent() {
  const tbody = document.getElementById("colabAccountsTableBody");
  const bindProxySel = document.getElementById("colabBindProxyId");
  const allAccounts = state.colabAccounts || [];
  const accounts = filterResourcesByScopes(allAccounts, state.serversScopes || [], "colab");
  const proxies = state.proxies || [];
  if (!state.expandedColabAccounts) state.expandedColabAccounts = new Set();

  if (bindProxySel) {
    const cur = bindProxySel.value;
    bindProxySel.innerHTML =
      `<option value="">直连 Google（不使用代理）</option>` +
      proxies.map((p) => `<option value="${p.id}" ${String(cur) === String(p.id) ? "selected" : ""}>代理: ${esc(p.name)} (${esc(p.url)})</option>`).join("");
  }

  populateTaskColabAccounts();

  const colabSum = document.getElementById("colabAccountsSummary");
  if (colabSum) {
    const totalCu = accounts.reduce((acc, a) => acc + Number(a.current_balance || 0), 0);
    colabSum.textContent = accounts.length ? `${accounts.length} 个账号 · 共 ${totalCu.toFixed(1)} CU` : "0 个账号";
  }

  if (!tbody) return;
  if (!accounts.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无匹配的 Google Colab 账号</td></tr>`;
    return;
  }
  tbody.innerHTML = accounts
    .map((a) => {
      const bal = Number(a.current_balance || 0).toFixed(2);
      const rate = Number(a.consumption_rate_hourly || 0).toFixed(2);
      const cnt = Number(a.assignments_count || 0);
      const synced = a.last_synced_at ? fmtTime(a.last_synced_at) : "-";
      const balColor = Number(a.current_balance || 0) > 10 ? "#34d399" : Number(a.current_balance || 0) > 0 ? "#fbbf24" : "var(--text-muted)";
      const isExpanded = state.expandedColabAccounts.has(a.id);
      const insts = (state.servers || []).filter((s) => s.provider === "colab" && s.colab_endpoint && Number(s.colab_account_id) === Number(a.id));

      let subRowHtml = "";
      if (isExpanded) {
        const instHtml = insts.length
          ? `<div class="colab-inst-list">${insts
              .map((s) => {
                const gpus = (s.last_metrics && s.last_metrics.gpus) || [];
                const gpuLabel = gpus.length ? formatGpuModelSummary(gpus) : (s.colab_accelerator || "Colab");
                const canRel = !!(state.user && (state.user.role === "admin" || s.owner_user_id === state.user.id));
                return `
                <div class="colab-inst-item">
                  <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                    <span style="font-weight:600;">${esc(s.name)}</span>
                    ${badgeHtml(s.status)}
                    <span class="mono" style="font-size:12px;color:var(--text-muted);">${esc(gpuLabel)}</span>
                    <span class="mono" style="font-size:12px;color:var(--text-muted);">${s.active_tasks || 0} 个运行中</span>
                  </div>
                  <div class="action-row">
                    <button type="button" class="btn btn-xs btn-primary" onclick="openServerDetail(${s.id})">详情</button>
                    <button type="button" class="btn btn-xs" onclick="openWebSsh(${s.id})">SSH</button>
                    <button type="button" class="btn btn-xs" onclick="openServerUploadModal(${s.id}, event)">上传</button>
                    ${canRel ? `<button type="button" class="btn btn-xs btn-warning" onclick="stopColabServer(${s.id}, '${esc(s.name)}')">释放</button>` : ""}
                  </div>
                </div>`;
              })
              .join("")}</div>`
          : `<div style="font-size:12px;color:var(--text-muted);">当前该账号下无运行中的 Colab 实例（创建任务时选择「Google Colab 算力」即可按需自动拉起）。</div>`;
        subRowHtml = `<tr class="colab-inst-subrow"><td colspan="7">${instHtml}</td></tr>`;
      }

      const canManageAcc = !!(state.user && (state.user.role === "admin" || a.owner_user_id === state.user.id));
      return `
      <tr class="colab-acc-row" onclick="toggleColabAccountRow(${a.id})">
        <td>
          <div style="font-weight:600;display:flex;align-items:center;gap:6px;">
            <span style="color:var(--text-muted);font-size:11px;display:inline-block;width:12px;">${isExpanded ? "▾" : "▸"}</span>
            <span>${esc(a.email)}</span>
            ${a.proxy_name ? `<span class="badge badge-purple" style="min-width:40px;height:18px;line-height:18px;font-size:10px;">${esc(a.proxy_name)}</span>` : ""}
          </div>
          ${a.last_error ? `<div style="font-size:11px;color:#f87171;padding-left:18px;" class="truncate" data-full="${esc(a.last_error)}">${esc(a.last_error)}</div>` : ""}
        </td>
        <td style="font-size:12.5px;color:var(--text-muted);">${esc(a.owner_display_name || a.owner_username || "-")}</td>
        <td class="mono" style="color:${balColor};font-weight:600;">${bal} CU</td>
        <td class="mono">${rate} /hr</td>
        <td class="mono">${Math.max(cnt, insts.filter((x) => x.status === "online").length)} 台</td>
        <td class="mono" style="font-size:12px;color:var(--text-muted);">${synced}</td>
        <td onclick="event.stopPropagation()">
          <div class="action-row">
            ${canManageAcc ? `<button type="button" class="btn btn-xs" onclick="openColabEditModal(${a.id})">编辑</button>` : ""}
            <button type="button" class="btn btn-xs" onclick="refreshColabAccount(${a.id})">刷新</button>
            ${canManageAcc ? `<button type="button" class="btn btn-xs btn-danger" onclick="deleteColabAccount(${a.id}, '${esc(a.email)}')">移除</button>` : ""}
          </div>
        </td>
      </tr>${subRowHtml}`;
    })
    .join("");
}

async function openColabModal() {
  if (!state.proxies) await loadProxies();
  renderColabModalContent();
  document.getElementById("colabOAuthCode").value = "";
  openModal("colabModal");
}

async function openColabOAuthPage() {
  try {
    const res = await api("/api/colab/oauth-url");
    state.colabCodeVerifier = res.code_verifier || "";
    window.open(res.auth_url, "_blank", "noopener");
    toast("已打开 Google 授权页，授权后请复制页面显示的授权码粘贴回来", "info");
  } catch (err) {
    toast(`获取授权链接失败: ${err.message}`, "error");
  }
}

async function submitColabBindAccount() {
  const codeOrUrl = (document.getElementById("colabOAuthCode").value || "").trim();
  const proxyId = document.getElementById("colabBindProxyId").value || "";
  if (!codeOrUrl) {
    toast("请先粘贴 Google 页面显示的授权码", "error");
    return;
  }
  try {
    toast("正在验证 Google 授权并查询算力余额...");
    const res = await api("/api/colab/accounts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        code_or_url: codeOrUrl,
        code_verifier: state.colabCodeVerifier || "",
        proxy_id: proxyId ? Number(proxyId) : null,
      }),
    });
    document.getElementById("colabOAuthCode").value = "";
    state.colabCodeVerifier = "";
    updateColabBindBtnState();
    toast(`已绑定 Google 账号: ${res.account.email}`, "success");
    closeModal("serverModal");
    await loadColabAccounts();
  } catch (err) {
    toast(`绑定失败: ${err.message}`, "error");
  }
}

async function refreshColabAccount(accountId) {
  try {
    await api(`/api/colab/accounts/${accountId}/refresh`, { method: "POST" });
    toast("算力余额已刷新", "success");
    await loadColabAccounts();
  } catch (err) {
    toast(`刷新失败: ${err.message}`, "error");
  }
}

async function refreshAllColabAccounts() {
  const allAccounts = state.colabAccounts || [];
  const accounts = filterResourcesByScopes(allAccounts, state.serversScopes || [], "colab");
  for (const a of accounts) {
    try {
      await api(`/api/colab/accounts/${a.id}/refresh`, { method: "POST" });
    } catch {}
  }
  await loadColabAccounts();
  toast("已刷新全部 Colab 账号余额", "success");
}

async function deleteColabAccount(accountId, email) {
  const ok = await confirmAction(`确定移除 Google Colab 账号「${email}」吗？`, "移除 Colab 账号", "移除");
  if (!ok) return;
  try {
    await api(`/api/colab/accounts/${accountId}/delete`, { method: "POST" });
    toast("已移除 Google 账号", "success");
    await loadColabAccounts();
  } catch (err) {
    toast(`移除失败: ${err.message}`, "error");
  }
}

async function submitColabProvision(e) {
  e.preventDefault();
  await withFormSubmit(e.target, async () => {
    const payload = {
      account_id: document.getElementById("colabProvAccountId").value || "auto",
      accelerator: document.getElementById("colabProvAccel").value || "T4",
      high_mem: document.getElementById("colabProvHighMem").checked,
      name: (document.getElementById("colabProvName").value || "").trim(),
      auto_stop_minutes: Number(document.getElementById("colabProvAutoStop").value || 15),
    };
    try {
      toast("正在向 Google Colab 申请算力实例，请稍候...");
      const res = await api("/api/colab/provision", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast(`Colab 算力节点「${res.server.name}」已开机并接入集群`, "success");
      closeModal("colabModal");
      fetchStateViaHttp();
    } catch (err) {
      toast(`申请算力失败: ${err.message}`, "error");
    }
  });
}

async function stopColabServer(serverId, name) {
  const ok = await confirmAction(`确定停机并释放 Colab 节点「${name}」吗？（释放后将停止扣除 Compute Units）`, "停机释放 Colab", "停机释放");
  if (!ok) return;
  try {
    await api(`/api/servers/${serverId}/colab/stop`, { method: "POST" });
    toast(`已释放 Colab 节点「${name}」`, "success");
    fetchStateViaHttp();
  } catch (err) {
    toast(`停机失败: ${err.message}`, "error");
  }
}

async function startColabServer(serverId, name) {
  try {
    toast(`正在重新拉起 Colab 节点「${name}」...`);
    await api(`/api/servers/${serverId}/colab/start`, { method: "POST" });
    toast(`Colab 节点「${name}」已开机，正在建立 SSH 连接...`, "success");
    fetchStateViaHttp();
  } catch (err) {
    toast(`开机失败: ${err.message}`, "error");
  }
}

/* ---------------- Init ---------------- */
async function boot() {
  initTaskCommandEditor();
  if (!state.token) {
    showAuthOverlay();
    return;
  }
  try {
    const user = await api("/api/auth/me");
    applyLoggedInUser(user);
    connectWebSocket();
  } catch {
    showAuthOverlay();
  }
}

async function openColabEditModal(accountId) {
  const acc = (state.colabAccounts || []).find((a) => a.id === accountId);
  if (!acc) return;
  document.getElementById("colabEditId").value = String(acc.id);
  document.getElementById("colabEditModalTitle").textContent = `编辑 Colab 账号 - ${acc.email}`;
  if (!state.proxies || !state.proxies.length) await loadProxies();
  const sel = document.getElementById("colabEditProxyId");
  if (sel) {
    sel.innerHTML =
      `<option value="">直连 Google（不使用代理）</option>` +
      (state.proxies || []).map((p) => `<option value="${p.id}" ${String(acc.proxy_id || "") === String(p.id) ? "selected" : ""}>${esc(p.name)} (${esc(p.url)})</option>`).join("");
  }
  const isAdmin = !!(state.user && state.user.role === "admin");
  const ownerRow = document.getElementById("colabEditOwnerRow");
  const groupsRow = document.getElementById("colabEditGroupsRow");
  if (ownerRow) {
    ownerRow.style.display = isAdmin ? "block" : "none";
    if (isAdmin) {
      if (!state.users || !state.users.length) state.users = await api("/api/users").catch(() => []);
      renderSearchSelect("colabEditOwnerSelect", {
        multiple: false,
        placeholder: "选择创建人...",
        options: [{ value: "", label: "未分配" }, ...(state.users || []).map((u) => ({ value: String(u.id), label: u.display_name || u.username, sub: u.username }))],
        value: acc.owner_user_id ? String(acc.owner_user_id) : "",
      });
    }
  }
  if (groupsRow) {
    groupsRow.style.display = isAdmin ? "block" : "none";
    if (isAdmin) {
      if (!state.resourceGroups || !state.resourceGroups.length) await loadResourceGroups();
      const assignedGids = (state.resourceGroups || []).filter((g) => (g.colab_account_ids || []).includes(acc.id)).map((g) => String(g.id));
      renderSearchSelect("colabEditGroupsSelect", {
        multiple: true,
        placeholder: "搜索并分配资源组...",
        options: (state.resourceGroups || []).map((g) => ({ value: String(g.id), label: g.name })),
        values: assignedGids,
      });
    }
  }
  openModal("colabEditModal");
}

async function submitColabEditForm(e) {
  e.preventDefault();
  const id = Number(document.getElementById("colabEditId").value);
  const proxyVal = document.getElementById("colabEditProxyId").value;
  const payload = { proxy_id: proxyVal ? Number(proxyVal) : null };
  if (state.user && state.user.role === "admin") {
    const ov = ssGetValues("colabEditOwnerSelect");
    payload.owner_user_id = ov ? Number(ov) : null;
    payload.group_ids = ssGetValues("colabEditGroupsSelect").map(Number).filter(Boolean);
  }
  try {
    await api(`/api/colab/accounts/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    toast("Colab 账号已更新", "success");
    closeModal("colabEditModal");
    await loadColabAccounts();
    await loadResourceGroups();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  }
}

/* ---------------- LLM Provider Keys & Relay Gateway ---------------- */

function _llmProviderLabel(providerId) {
  const p = (state.llmProviders || []).find((x) => x.id === providerId);
  return p ? p.name : (providerId || "自定义厂商");
}

function _llmFormatLabel(fmt) {
  const map = {
    openai: "OpenAI",
    anthropic: "Anthropic",
    gemini: "Gemini",
    custom: "Custom",
  };
  return map[fmt] || fmt || "OpenAI";
}

function _llmRelayBaseForKey(key) {
  const origin = window.location.origin;
  const root = (state.llmRelayInfo && state.llmRelayInfo.relay_root_url) || `${origin}${BASE_PATH}/llm`;
  const openaiUrl = (state.llmRelayInfo && state.llmRelayInfo.relay_openai_base_url) || `${root}/v1`;
  const fmt = (key && key.api_format) || "openai";
  if (fmt === "anthropic" || fmt === "gemini") return root;
  return openaiUrl;
}

function _copyString(text, okMsg = "已复制到剪贴板") {
  if (!text) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(
      () => toast(okMsg, "success"),
      () => toast("复制失败，请手动复制", "error")
    );
  } else {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      toast(okMsg, "success");
    } catch (_) {
      toast("复制失败，请手动复制", "error");
    }
    document.body.removeChild(ta);
  }
}

function copyLlmInput(inputId) {
  const el = document.getElementById(inputId);
  if (el && el.value) _copyString(el.value);
}

async function loadLlmView() {
  await Promise.all([loadLlmProviders(), loadLlmKeys(), loadProxies()]);
}

async function loadLlmProviders() {
  try {
    const data = await api("/api/llm/providers");
    state.llmProviders = data.providers || [];
    state.llmRelayInfo = data;
    const oaiEl = document.getElementById("llmRelayOpenAiUrl");
    const rootEl = document.getElementById("llmRelayRootUrl");
    if (oaiEl) oaiEl.value = data.relay_openai_base_url || `${window.location.origin}${BASE_PATH}/llm/v1`;
    if (rootEl) rootEl.value = data.relay_root_url || `${window.location.origin}${BASE_PATH}/llm`;
    renderLlmProviderPicker();
    renderLlmProviderFilters();
  } catch (err) {
    toast(`加载模型厂商列表失败: ${err.message}`, "error");
  }
}

async function loadLlmKeys() {
  try {
    state.llmKeys = (await api("/api/llm/keys")) || [];
    renderLlmProviderFilters();
    renderLlmKeysTable();
  } catch (err) {
    toast(`加载模型密钥失败: ${err.message}`, "error");
  }
}

function setLlmProviderFilter(pid) {
  state.llmProviderFilter = pid || "all";
  renderLlmProviderFilters();
  renderLlmKeysTable();
}

function renderLlmProviderFilters() {
  const bar = document.getElementById("llmProviderFilterBar");
  if (!bar) return;
  const keys = state.llmKeys || [];
  const counts = {};
  keys.forEach((k) => {
    counts[k.provider] = (counts[k.provider] || 0) + 1;
  });
  const activeProviders = Object.keys(counts);
  const chips = [
    `<button type="button" class="chip ${state.llmProviderFilter === "all" ? "active" : ""}" onclick="setLlmProviderFilter('all')">全部 ${keys.length}</button>`,
  ];
  activeProviders.forEach((pid) => {
    chips.push(
      `<button type="button" class="chip ${state.llmProviderFilter === pid ? "active" : ""}" onclick="setLlmProviderFilter('${esc(pid)}')">${esc(_llmProviderLabel(pid))} ${counts[pid]}</button>`
    );
  });
  bar.innerHTML = chips.join("");
}

function renderLlmKeysTable() {
  const tbody = document.getElementById("llmKeysBody");
  const countEl = document.getElementById("llmKeysCount");
  if (!tbody) return;
  const all = state.llmKeys || [];
  const q = ((document.getElementById("llmSearchInput") || {}).value || "").trim().toLowerCase();
  const list = all.filter((k) => {
    if (state.llmProviderFilter !== "all" && k.provider !== state.llmProviderFilter) return false;
    if (!q) return true;
    const hay = `${k.name} ${k.provider} ${_llmProviderLabel(k.provider)} ${k.base_url} ${k.default_model} ${k.notes}`.toLowerCase();
    return hay.includes(q);
  });
  if (countEl) countEl.textContent = `${list.length} / ${all.length} 条`;

  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-state" style="padding:36px;">${
      all.length ? "没有匹配的模型密钥" : "暂无个人模型密钥，点击右上角「+ 添加模型密钥」配置"
    }</td></tr>`;
    return;
  }

  tbody.innerHTML = list
    .map((k) => {
      const providerName = _llmProviderLabel(k.provider);
      const fmtLabel = _llmFormatLabel(k.api_format);
      const proxyHtml = k.use_proxy
        ? `<div class="llm-cell-main" data-tip="${esc(k.proxy_url)}"><span class="badge badge-info">${esc(k.proxy_name || "已启用代理")}</span></div><div class="llm-cell-sub mono">${esc(k.proxy_url)}</div>`
        : `<span style="color:var(--text-muted);font-size:12px;">直连</span>`;
      const statusBadge = k.is_active
        ? `<span class="badge badge-success">已启用</span>`
        : `<span class="badge badge-muted">已停用</span>`;
      const errTip = k.last_error
        ? `<span class="badge badge-danger" data-tip="${esc(k.last_error)}">异常</span>`
        : "";
      const usedMeta = k.last_used_at
        ? `${k.request_count || 0} 次 · ${fmtDateTimeShort(k.last_used_at)}`
        : `${k.request_count || 0} 次调用`;
      const modelsCount = (k.available_models || []).length;
      const modelMetaHtml = modelsCount
        ? `<span class="badge badge-info" style="font-size:10.5px;">${modelsCount} 个模型</span>`
        : "";
      return `
      <tr>
        <td>
          <div class="llm-cell-main" data-full="${esc(k.name)}">${esc(k.name)}</div>
          <div class="llm-cell-sub">
            <span class="badge">${esc(providerName)}</span>
            <span class="mono">${esc(fmtLabel)}</span>
          </div>
        </td>
        <td>
          <div class="llm-cell-main mono" style="font-size:12px;font-weight:500;" data-full="${esc(k.base_url)}">${esc(k.base_url)}</div>
          <div class="llm-cell-sub mono"><span>${esc(k.default_model || "未指定默认模型")}</span>${modelMetaHtml}</div>
        </td>
        <td>${proxyHtml}</td>
        <td>
          <div class="mono" style="font-size:12px;color:var(--text-muted);">${esc(k.api_key_masked || "已加密")}</div>
          <div class="llm-token-row">
            <button type="button" class="llm-token-chip mono" data-tip="点击复制平台转发令牌" onclick="copyLlmRelayToken(${k.id})">${esc(k.relay_token_prefix || "cp_llm_...")}</button>
          </div>
        </td>
        <td>
          <div style="display:flex;align-items:center;gap:6px;">${statusBadge}${errTip}</div>
          <div class="llm-cell-sub">${esc(usedMeta)}</div>
        </td>
        <td style="text-align:right;">
          <div class="action-row" style="justify-content:flex-end;">
            <button type="button" class="btn btn-xs btn-primary" onclick="openLlmUsageModal(${k.id})">接入</button>
            <button type="button" class="btn btn-xs" id="llmTestBtn-${k.id}" onclick="testLlmKey(${k.id})">测试</button>
            <button type="button" class="btn btn-xs" onclick="openLlmKeyModal(${k.id})">编辑</button>
            <button type="button" class="btn btn-xs btn-danger" onclick="deleteLlmKey(${k.id}, '${esc(k.name)}')">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");
}

function renderLlmProviderPicker() {
  const grid = document.getElementById("llmProviderGrid");
  if (!grid) return;
  const cur = (document.getElementById("llmProviderId") || {}).value || "openai";
  const providers = state.llmProviders || [];
  grid.innerHTML = providers
    .map((p) => {
      const active = p.id === cur ? "active" : "";
      const meta = p.id === "custom" ? "任意兼容地址" : (p.suggest_proxy ? "建议代理" : "国内直连");
      return `
      <button type="button" class="llm-provider-pill ${active}" data-provider="${esc(p.id)}" onclick="selectLlmProvider('${esc(p.id)}')">
        <span class="llm-provider-pill-name">${esc(p.name)}</span>
        <span class="llm-provider-pill-meta">${esc(meta)}</span>
      </button>`;
    })
    .join("");
}

function selectLlmProvider(providerId, preserveCustomValues = false) {
  const pidEl = document.getElementById("llmProviderId");
  if (pidEl) pidEl.value = providerId;
  document.querySelectorAll("#llmProviderGrid .llm-provider-pill").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.provider === providerId);
  });
  const preset = (state.llmProviders || []).find((p) => p.id === providerId);
  if (!preset || preserveCustomValues) return;

  const baseEl = document.getElementById("llmBaseUrl");
  const fmtEl = document.getElementById("llmApiFormat");
  const keyEl = document.getElementById("llmApiKey");

  if (baseEl) {
    baseEl.value = preset.base_url || "";
    baseEl.placeholder = preset.base_url || "https://your-llm-gateway.example.com/v1";
  }
  if (fmtEl) fmtEl.value = preset.api_format || "openai";
  state.llmModalModels = [];
  state.llmModalSelectedModel = preset.default_model || "";
  renderLlmModalModelSelect();
  if (keyEl && !document.getElementById("llmKeyId").value) {
    keyEl.placeholder = preset.key_placeholder || "输入上游 API Key";
  }
}

function renderLlmModalModelSelect() {
  const models = state.llmModalModels || [];
  const selected = state.llmModalSelectedModel || "";
  const opts = models.map((m) => ({ value: m, label: m }));
  if (selected && !models.includes(selected)) {
    opts.unshift({ value: selected, label: selected });
  }
  renderSearchSelect("llmModelSelect", {
    multiple: false,
    allowCustom: true,
    placeholder: models.length ? "搜索并选择默认模型..." : "先点右侧拉取模型，或直接输入搜索",
    emptyText: "输入自定义模型名回车或点击上方使用",
    options: opts,
    value: selected,
    onChange: (val) => {
      state.llmModalSelectedModel = val || "";
    },
  });
  const countEl = document.getElementById("llmModalModelsCount");
  if (countEl) {
    countEl.textContent = models.length ? `已获取 ${models.length} 个模型` : "";
  }
}

async function fetchLlmModelsForModal() {
  const keyIdVal = document.getElementById("llmKeyId").value;
  const baseUrl = (document.getElementById("llmBaseUrl").value || "").trim();
  const apiKey = (document.getElementById("llmApiKey").value || "").trim();
  const apiFormat = document.getElementById("llmApiFormat").value || "openai";
  const proxyVal = document.getElementById("llmProxyId").value;

  if (!baseUrl) {
    toast("请先填写接口地址 Base URL", "error");
    return;
  }
  if (!apiKey && !keyIdVal) {
    toast("请先填写上游 API Key", "error");
    return;
  }

  const btn = document.getElementById("llmFetchModelsBtn");
  const oldText = btn ? btn.textContent : "拉取模型";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "拉取中...";
  }
  try {
    const payload = {
      base_url: baseUrl,
      api_key: apiKey,
      api_format: apiFormat,
      proxy_id: proxyVal ? Number(proxyVal) : null,
    };
    if (keyIdVal) payload.key_id = Number(keyIdVal);
    const res = await api("/api/llm/models/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      toast(res.message || "拉取模型列表失败", "error");
      return;
    }
    state.llmModalModels = res.models || [];
    if (!state.llmModalSelectedModel && state.llmModalModels.length) {
      state.llmModalSelectedModel = state.llmModalModels[0];
    }
    renderLlmModalModelSelect();
    toast(res.message || `已拉取 ${state.llmModalModels.length} 个模型`, "success");
    if (state.llmModalModels.length) {
      const wrap = document.getElementById("llmModelSelect");
      if (wrap && !wrap.classList.contains("open")) ssToggleOpen("llmModelSelect");
    }
  } catch (err) {
    toast(`拉取模型失败: ${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  }
}

function toggleLlmKeyVisibility() {
  const inp = document.getElementById("llmApiKey");
  const btn = document.getElementById("llmApiKeyToggleBtn");
  if (!inp || !btn) return;
  const isPw = inp.type === "password";
  inp.type = isPw ? "text" : "password";
  btn.textContent = isPw ? "隐藏" : "显示";
}

function populateLlmProxySelect(selectedId = "") {
  const sel = document.getElementById("llmProxyId");
  if (!sel) return;
  const curVal = selectedId ? String(selectedId) : "";
  const proxies = state.proxies || [];
  sel.innerHTML =
    `<option value="">直连</option>` +
    proxies
      .map((p) => `<option value="${p.id}" ${curVal === String(p.id) ? "selected" : ""}>${esc(p.name)} (${esc(p.url)})</option>`)
      .join("");
}

async function openLlmKeyModal(keyId = null) {
  if (!state.llmProviders || !state.llmProviders.length) await loadLlmProviders();
  if (!state.proxies || !state.proxies.length) await loadProxies();

  const form = document.getElementById("llmKeyForm");
  if (form) form.reset();
  const keyInp = document.getElementById("llmApiKey");
  const toggleBtn = document.getElementById("llmApiKeyToggleBtn");
  if (keyInp) keyInp.type = "password";
  if (toggleBtn) toggleBtn.textContent = "显示";

  const isEdit = !!keyId;
  const existing = isEdit ? (state.llmKeys || []).find((k) => k.id === keyId) : null;
  document.getElementById("llmKeyId").value = existing ? String(existing.id) : "";
  document.getElementById("llmKeyModalTitle").textContent = existing ? `编辑模型密钥 · ${existing.name}` : "添加模型密钥";
  document.getElementById("llmApiKeyHint").textContent = existing ? "留空保持不变" : "*";
  if (keyInp) keyInp.required = !existing;

  renderLlmProviderPicker();

  if (existing) {
    selectLlmProvider(existing.provider || "custom", true);
    document.getElementById("llmKeyName").value = existing.name || "";
    document.getElementById("llmApiFormat").value = existing.api_format || "openai";
    document.getElementById("llmBaseUrl").value = existing.base_url || "";
    document.getElementById("llmNotes").value = existing.notes || "";
    document.getElementById("llmIsActive").checked = !!existing.is_active;
    if (keyInp) keyInp.placeholder = `当前: ${existing.api_key_masked || "已加密"}，留空保持不变`;
    populateLlmProxySelect(existing.proxy_id || "");
    state.llmModalModels = Array.isArray(existing.available_models) ? [...existing.available_models] : [];
    state.llmModalSelectedModel = existing.default_model || "";
    renderLlmModalModelSelect();
  } else {
    selectLlmProvider("openai", false);
    document.getElementById("llmIsActive").checked = true;
    populateLlmProxySelect("");
  }

  openModal("llmKeyModal");
}

async function submitLlmKeyForm(e) {
  e.preventDefault();
  const id = document.getElementById("llmKeyId").value;
  const proxyVal = document.getElementById("llmProxyId").value;
  const apiKeyVal = document.getElementById("llmApiKey").value.trim();

  const payload = {
    provider: document.getElementById("llmProviderId").value || "custom",
    name: document.getElementById("llmKeyName").value.trim(),
    api_format: document.getElementById("llmApiFormat").value,
    base_url: document.getElementById("llmBaseUrl").value.trim(),
    default_model: (state.llmModalSelectedModel || "").trim(),
    is_active: document.getElementById("llmIsActive").checked,
    notes: document.getElementById("llmNotes").value.trim(),
  };
  if (Array.isArray(state.llmModalModels) && state.llmModalModels.length) {
    payload.available_models = state.llmModalModels;
  }

  if (proxyVal) {
    payload.proxy_id = Number(proxyVal);
  } else if (id) {
    payload.clear_proxy = true;
  } else {
    payload.proxy_id = null;
  }

  if (apiKeyVal) {
    payload.api_key = apiKeyVal;
  } else if (!id) {
    toast("请输入上游 API Key", "error");
    return;
  }

  const btn = document.getElementById("llmKeySaveBtn");
  if (btn) btn.disabled = true;
  try {
    if (id) {
      await api(`/api/llm/keys/${id}/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("模型密钥已更新", "success");
    } else {
      const created = await api("/api/llm/keys", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("模型密钥已保存", "success");
      closeModal("llmKeyModal");
      await loadLlmKeys();
      if (created && created.id) openLlmUsageModal(created.id);
      return;
    }
    closeModal("llmKeyModal");
    await loadLlmKeys();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function copyLlmRelayToken(keyId) {
  const k = (state.llmKeys || []).find((x) => x.id === keyId);
  if (!k || !k.relay_token) {
    toast("未找到转发令牌", "error");
    return;
  }
  _copyString(k.relay_token, "已复制平台转发令牌");
}

async function testLlmKey(keyId) {
  const btn = document.getElementById(`llmTestBtn-${keyId}`);
  const oldText = btn ? btn.textContent : "测试";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "测试中...";
  }
  try {
    const res = await api(`/api/llm/keys/${keyId}/test`, { method: "POST" });
    toast(res.message || (res.ok ? "连接成功" : "连接失败"), res.ok ? "success" : "error");
    await loadLlmKeys();
  } catch (err) {
    toast(`测试失败: ${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  }
}

async function deleteLlmKey(keyId, name) {
  if (!(await confirmAction({
    title: "确认删除模型密钥",
    message: `确定删除模型密钥「${name}」吗？删除后对应平台转发令牌将立即失效。`,
    confirmText: "确认删除",
    danger: true,
  }))) return;
  try {
    await api(`/api/llm/keys/${keyId}/delete`, { method: "POST" });
    toast("模型密钥已删除", "success");
    await loadLlmKeys();
  } catch (err) {
    toast(`删除失败: ${err.message}`, "error");
  }
}

function renderLlmUsageModelSelect() {
  const models = state.llmUsageModels || [];
  const selected = state.llmUsageSelectedModel || "";
  const opts = models.map((m) => ({ value: m, label: m }));
  if (selected && !models.includes(selected)) {
    opts.unshift({ value: selected, label: selected });
  }
  renderSearchSelect("llmUsageModelSelect", {
    multiple: false,
    allowCustom: true,
    placeholder: "搜索或输入调用模型...",
    emptyText: "输入自定义模型名",
    options: opts,
    value: selected,
    onChange: (val) => {
      state.llmUsageSelectedModel = val || "";
      renderLlmUsageSnippet();
    },
  });
}

async function refreshLlmUsageModels(force = false) {
  const kid = state.llmUsageKeyId;
  if (!kid) return;
  const btn = document.getElementById("llmUsageRefreshModelsBtn");
  const metaEl = document.getElementById("llmUsageModelsMeta");
  const oldText = btn ? btn.textContent : "刷新模型";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "同步中...";
  }
  try {
    const mode = force ? "true" : "auto";
    const res = await api(`/api/llm/keys/${kid}/models?refresh=${mode}`);
    if (res && Array.isArray(res.models)) {
      state.llmUsageModels = res.models;
      if (!state.llmUsageSelectedModel && res.models.length) {
        state.llmUsageSelectedModel = res.models[0];
      }
      renderLlmUsageModelSelect();
      renderLlmUsageSnippet();
      if (metaEl) {
        const tsText = res.models_synced_at ? ` · 更新于 ${fmtDateTimeShort(res.models_synced_at)}` : "";
        metaEl.textContent = `共 ${res.models.length} 个模型${tsText}`;
      }
      if (res.refreshed) {
        await loadLlmKeys();
        if (force) toast(res.message || `已同步 ${res.models.length} 个最新模型`, "success");
      } else if (force && !res.ok) {
        toast(res.message || "刷新模型列表失败", "error");
      }
    }
  } catch (err) {
    if (force) toast(`刷新模型失败: ${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  }
}

function openLlmUsageModal(keyId) {
  const k = (state.llmKeys || []).find((x) => x.id === keyId);
  if (!k) return;
  state.llmUsageKeyId = keyId;
  state.llmUsageTab = "env";
  state.llmUsageModels = Array.isArray(k.available_models) ? [...k.available_models] : [];
  state.llmUsageSelectedModel = k.default_model || (state.llmUsageModels[0] || "");
  document.getElementById("llmUsageTitle").textContent = `客机接入示例 · ${k.name}`;
  document.getElementById("llmUsageSub").textContent = `${_llmProviderLabel(k.provider)} · ${_llmFormatLabel(k.api_format)} · ${k.use_proxy ? `代理: ${k.proxy_name}` : "直连"}`;
  document.getElementById("llmUsageBaseUrl").value = _llmRelayBaseForKey(k);
  document.getElementById("llmUsageToken").value = k.relay_token || "";
  const metaEl = document.getElementById("llmUsageModelsMeta");
  if (metaEl) {
    const tsText = k.models_synced_at ? ` · 更新于 ${fmtDateTimeShort(k.models_synced_at)}` : "";
    metaEl.textContent = state.llmUsageModels.length ? `共 ${state.llmUsageModels.length} 个模型${tsText}` : "正在检查最新模型...";
  }
  renderLlmUsageModelSelect();
  setLlmUsageTab("env");
  openModal("llmUsageModal");
  refreshLlmUsageModels(false);
}

function setLlmUsageTab(tab) {
  state.llmUsageTab = tab;
  document.getElementById("llmTabEnv").classList.toggle("active", tab === "env");
  document.getElementById("llmTabPython").classList.toggle("active", tab === "python");
  document.getElementById("llmTabCurl").classList.toggle("active", tab === "curl");
  renderLlmUsageSnippet();
}

function renderLlmUsageSnippet() {
  const k = (state.llmKeys || []).find((x) => x.id === state.llmUsageKeyId);
  const codeEl = document.getElementById("llmUsageCode");
  if (!k || !codeEl) return;

  const baseUrl = _llmRelayBaseForKey(k);
  const token = k.relay_token || "<YOUR_RELAY_TOKEN>";
  const model = state.llmUsageSelectedModel || k.default_model || (k.api_format === "anthropic" ? "claude-sonnet-4-20250514" : "gpt-4o-mini");
  const fmt = k.api_format || "openai";

  let text = "";
  if (state.llmUsageTab === "env") {
    if (fmt === "anthropic") {
      text = `ANTHROPIC_BASE_URL=${baseUrl}\nANTHROPIC_API_KEY=${token}\nANTHROPIC_MODEL=${model}`;
    } else if (fmt === "gemini") {
      text = `GEMINI_API_BASE=${baseUrl}\nGEMINI_API_KEY=${token}\nGEMINI_MODEL=${model}`;
    } else {
      text = `OPENAI_BASE_URL=${baseUrl}\nOPENAI_API_KEY=${token}\nOPENAI_MODEL=${model}`;
    }
  } else if (state.llmUsageTab === "python") {
    if (fmt === "anthropic") {
      text =
        `import anthropic\n\n` +
        `client = anthropic.Anthropic(\n` +
        `    base_url="${baseUrl}",\n` +
        `    api_key="${token}",\n` +
        `)\n` +
        `msg = client.messages.create(\n` +
        `    model="${model}",\n` +
        `    max_tokens=256,\n` +
        `    messages=[{"role": "user", "content": "Hello"}],\n` +
        `)\n` +
        `print(msg.content[0].text)`;
    } else {
      text =
        `from openai import OpenAI\n\n` +
        `client = OpenAI(\n` +
        `    base_url="${baseUrl}",\n` +
        `    api_key="${token}",\n` +
        `)\n` +
        `resp = client.chat.completions.create(\n` +
        `    model="${model}",\n` +
        `    messages=[{"role": "user", "content": "Hello"}],\n` +
        `)\n` +
        `print(resp.choices[0].message.content)`;
    }
  } else {
    if (fmt === "anthropic") {
      text =
        `curl -sS "${baseUrl}/v1/messages" \\\n` +
        `  -H "x-api-key: ${token}" \\\n` +
        `  -H "anthropic-version: 2023-06-01" \\\n` +
        `  -H "content-type: application/json" \\\n` +
        `  -d '{"model":"${model}","max_tokens":128,"messages":[{"role":"user","content":"Hello"}]}'`;
    } else if (fmt === "gemini") {
      text =
        `curl -sS "${baseUrl}/v1beta/models/${model}:generateContent" \\\n` +
        `  -H "x-goog-api-key: ${token}" \\\n` +
        `  -H "content-type: application/json" \\\n` +
        `  -d '{"contents":[{"parts":[{"text":"Hello"}]}]}'`;
    } else {
      text =
        `curl -sS "${baseUrl}/chat/completions" \\\n` +
        `  -H "Authorization: Bearer ${token}" \\\n` +
        `  -H "Content-Type: application/json" \\\n` +
        `  -d '{"model":"${model}","messages":[{"role":"user","content":"Hello"}]}'`;
    }
  }
  codeEl.textContent = text;
}

function copyLlmUsageSnippet() {
  const codeEl = document.getElementById("llmUsageCode");
  if (codeEl && codeEl.textContent) _copyString(codeEl.textContent, "已复制接入代码");
}

async function rotateLlmRelayToken() {
  const kid = state.llmUsageKeyId;
  if (!kid) return;
  if (!(await confirmAction({
    title: "确认重置平台转发令牌",
    message: "重置后旧的平台转发令牌将立即失效，客机任务需要更新为新令牌。",
    confirmText: "确认重置",
    danger: true,
  }))) return;
  try {
    const updated = await api(`/api/llm/keys/${kid}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rotate_relay_token: true }),
    });
    toast("转发令牌已重置", "success");
    await loadLlmKeys();
    if (updated && updated.id) openLlmUsageModal(updated.id);
  } catch (err) {
    toast(`重置失败: ${err.message}`, "error");
  }
}

boot();

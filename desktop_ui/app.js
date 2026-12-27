"use strict";

const DESKTOP_TOKEN = document.querySelector('meta[name="vcp-desktop-token"]')?.content || "";
const byId = (id) => document.getElementById(id);

let currentState = null;
let cachedAgents = [];
let cachedTools = [];
let cachedDevices = [];
let selectedAgentName = "";
let selectedToolName = "";
let selectedDeviceName = "";
let activeTabName = "overview";
let activeLogSource = "all";
let lastCallLogs = [];
let lastKnownTcrTotal = 0;
const expandedLogIds = new Set();
const tcrDetailCache = new Map();
const tcrLoadingIds = new Set();

function toast(text, tone = "info") {
  const container = byId("toast-container");
  const el = document.createElement("div");
  el.className = "toast";
  el.dataset.tone = tone;
  el.textContent = text;
  container.append(el);
  setTimeout(() => el.remove(), 3400);
}

async function api(path, options = {}) {
  const headers = {
    "X-Desktop-Token": DESKTOP_TOKEN,
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...(options.headers || {}),
  };
  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `请求失败（HTTP ${res.status}）`);
  }
  return data;
}

function setTile(id, okVal, latencyMs) {
  const tile = byId(id);
  if (!tile) return;
  const stateEl = tile.querySelector(".tile-state");
  const msText = typeof latencyMs === "number" ? ` · ${latencyMs} ms` : "";
  if (okVal === true) {
    tile.dataset.ok = "true";
    stateEl.textContent = `已连通${msText}`;
  } else if (okVal === false) {
    tile.dataset.ok = "false";
    stateEl.textContent = `未连通${msText}`;
  } else {
    tile.dataset.ok = "unknown";
    stateEl.textContent = "未检测";
  }
}

function renderState(state) {
  currentState = state;
  const svc = state.service || {};
  const ts = state.tailscale || {};
  const vcp = state.vcp || {};
  const health = vcp.health || {};
  const cfg = state.config || {};

  const badgeSvc = byId("badge-service");
  badgeSvc.textContent = svc.running ? "运行中" : "已停止";
  badgeSvc.dataset.tone = svc.running ? "success" : "muted";

  byId("ov-port").textContent = String(svc.port || 8770);
  byId("ov-mount").textContent = svc.mountPath || "/vcp";
  const extHint = svc.extensionHostRunning ? "（检测到扩展 18770 同时在线）" : "";
  byId("ov-source").textContent = (svc.running ? (svc.source || "运行中") : "未启动") + extHint;
  byId("ov-url-preview").textContent = svc.urlPreview || "—";

  byId("btn-svc-start").disabled = Boolean(svc.running);
  byId("btn-svc-stop").disabled = !svc.running;
  byId("btn-svc-restart").disabled = !svc.running;

  const badgeFunnel = byId("badge-funnel");
  if (ts.funnel === "on") {
    badgeFunnel.textContent = "公网已开启";
    badgeFunnel.dataset.tone = "success";
  } else if (ts.funnel === "conflict") {
    badgeFunnel.textContent = "路径冲突";
    badgeFunnel.dataset.tone = "danger";
  } else if (ts.funnel === "off") {
    badgeFunnel.textContent = "已关闭";
    badgeFunnel.dataset.tone = "muted";
  } else {
    badgeFunnel.textContent = "不可用";
    badgeFunnel.dataset.tone = "warn";
  }

  byId("ov-host").textContent = ts.hostname || "未连接 Tailscale";
  byId("sidebar-host").textContent = ts.hostname || "未连接 Tailscale";
  byId("ov-funnel-msg").textContent = ts.message || "—";

  const otherKeys = Object.keys(ts.otherHandlers || {});
  byId("ov-coexist").textContent = otherKeys.length
    ? `与现有路由和平共存：${otherKeys.map((k) => `${k} → ${ts.otherHandlers[k]}`).join("；")}`
    : "无其他冲突路由";

  byId("btn-funnel-on").disabled = !svc.running || ts.funnel === "on" || !ts.hostname;
  byId("btn-funnel-off").disabled = ts.funnel !== "on";

  const lat = vcp.latencies || {};
  setTile("tile-memory", health.memoryApi, lat.memoryApiMs);
  setTile("tile-humantool", health.humanTool, lat.humanToolMs);
  setTile("tile-bridge", health.antigravityBridge, lat.antigravityBridgeMs);
  setTile("tile-pf", health.projectForge, lat.projectForgeMs);

  const metricsBox = byId("ov-metrics-strip");
  if (metricsBox) {
    const m = vcp.metrics || {};
    const wd = state.watchdog || {};
    const parts = [
      `请求 ${m.totalRequests ?? 0}`,
      `成功率 ${m.successRate ?? 100}%`,
      `均耗时 ${m.avgMs ?? 0}ms`,
      `P95 ${m.p95Ms ?? 0}ms`,
      `重试 ${m.retryCount ?? 0}`,
      `日志 ${cfg.logLevel || "verbose"}`,
    ];
    if (wd.lastRecoveryAt) parts.push(`最近恢复 ${wd.lastRecoveryAt}`);
    if ((wd.consecutiveFailures || 0) > 0) parts.push(`守护退避 ${wd.backoffSeconds || 0}s`);
    metricsBox.textContent = parts.join("  |  ");
  }

  if (typeof vcp.agentCount === "number") {
    byId("ov-scale").textContent = `当前默认角色：${vcp.activeAgent || "无"} · ${vcp.agentCount} 位角色 · ${vcp.callablePluginCount ?? 0}/${vcp.pluginCount ?? 0} 个可调用工具`;
  } else {
    byId("ov-scale").textContent = vcp.error || "尚未探测到 VCP 目录";
  }

  byId("nav-log-count").textContent = String(state.logsCount ?? 0);

  // 同步设置表单
  byId("cfg-port").value = String(cfg.port || 8770);
  byId("cfg-mount").value = cfg.mountPath || "/vcp";
  byId("cfg-auto-start").checked = cfg.autoStartService !== false;
  byId("cfg-auto-keepalive").checked = cfg.autoKeepAlive !== false;
  byId("cfg-win-startup").checked = cfg.windowsStartup === true;
  if (byId("cfg-log-level")) byId("cfg-log-level").value = cfg.logLevel || "verbose";
  if (byId("cfg-http-retry")) byId("cfg-http-retry").value = String(cfg.httpRetryCount ?? 2);
  if (byId("cfg-http-connect-timeout")) byId("cfg-http-connect-timeout").value = String(cfg.httpConnectTimeout ?? 5);
  byId("cfg-vcp-url").value = cfg.vcpUrl || "";
  byId("cfg-ht-url").value = cfg.humanToolUrl || "";
  byId("cfg-user").value = cfg.defaultUserName || "";
  if (byId("cfg-default-agent")) byId("cfg-default-agent").value = cfg.defaultAgent || "";
  byId("cfg-secrets-file").value = cfg.secretsFile || "";
  byId("cfg-toolbox-root").value = cfg.vcpToolBoxRoot || "";
  byId("cfg-studio-root").value = cfg.studioRoot || "";
  if (byId("cfg-godot-device")) byId("cfg-godot-device").value = cfg.godotTargetDevice || "";
  if (byId("cfg-godot-transport")) byId("cfg-godot-transport").value = cfg.godotTransport || "auto";
  if (byId("cfg-godot-exe")) byId("cfg-godot-exe").value = cfg.godotExecutable || "";
  if (byId("cfg-godot-ssh")) byId("cfg-godot-ssh").value = cfg.godotSshHost || "";
  if (byId("cfg-godot-root")) byId("cfg-godot-root").value = cfg.godotProjectsRoot || "";
  if (byId("cfg-godot-project")) byId("cfg-godot-project").value = cfg.godotDefaultProject || "";
  if (byId("cfg-godot-port")) byId("cfg-godot-port").value = String(cfg.godotAddonPort || 6505);
  const gTokPill = byId("pill-local-godot-token");
  if (gTokPill) {
    gTokPill.textContent = cfg.hasLocalGodotAddonToken ? "已设置" : "未设置";
    gTokPill.dataset.tone = cfg.hasLocalGodotAddonToken ? "info" : "muted";
  }

  const memPill = byId("pill-local-mem");
  memPill.textContent = cfg.hasLocalMemoryToken ? "已本地覆写" : "自动继承";
  memPill.dataset.tone = cfg.hasLocalMemoryToken ? "info" : "muted";
  const htPill = byId("pill-local-ht");
  htPill.textContent = cfg.hasLocalHumanToolToken ? "已本地覆写" : "自动继承";
  htPill.dataset.tone = cfg.hasLocalHumanToolToken ? "info" : "muted";

  byId("cfg-sources-info").textContent = `本地覆盖文件：${cfg.configPath || "—"}`;
}

async function refreshState(silent = false) {
  try {
    const state = await api(silent ? "/api/state" : "/api/state?force=1");
    renderState(state);
    if (!silent) toast("状态已刷新。", "success");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function runButtonAction(button, fn, successText) {
  button.disabled = true;
  try {
    const res = await fn();
    if (res && res.service) renderState(res);
    if (successText) toast(successText, "success");
    await refreshLogs();
  } catch (err) {
    toast(err.message, "error");
    await refreshState(true);
  } finally {
    if (currentState) renderState(currentState);
  }
}

function readConfigPayload() {
  return {
    port: Number(byId("cfg-port").value || 8770),
    mountPath: byId("cfg-mount").value.trim() || "/vcp",
    autoStartService: Boolean(byId("cfg-auto-start")?.checked),
    autoKeepAlive: Boolean(byId("cfg-auto-keepalive")?.checked),
    windowsStartup: Boolean(byId("cfg-win-startup")?.checked),
    logLevel: byId("cfg-log-level")?.value || "verbose",
    httpRetryCount: Number(byId("cfg-http-retry")?.value ?? 2),
    httpConnectTimeout: Number(byId("cfg-http-connect-timeout")?.value ?? 5),
    vcpUrl: byId("cfg-vcp-url").value.trim(),
    humanToolUrl: byId("cfg-ht-url").value.trim(),
    defaultUserName: byId("cfg-user").value.trim(),
    defaultAgent: byId("cfg-default-agent")?.value.trim() || "",
    secretsFile: byId("cfg-secrets-file").value.trim(),
    vcpToolBoxRoot: byId("cfg-toolbox-root").value.trim(),
    studioRoot: byId("cfg-studio-root").value.trim(),
    godotTargetDevice: byId("cfg-godot-device")?.value.trim() || "",
    godotTransport: byId("cfg-godot-transport")?.value || "auto",
    godotExecutable: byId("cfg-godot-exe")?.value.trim() || "",
    godotSshHost: byId("cfg-godot-ssh")?.value.trim() || "",
    godotProjectsRoot: byId("cfg-godot-root")?.value.trim() || "",
    godotDefaultProject: byId("cfg-godot-project")?.value.trim() || "",
    godotAddonPort: Number(byId("cfg-godot-port")?.value || 6505),
    godotAddonToken: byId("cfg-godot-token")?.value.trim() || "",
    clearGodotAddonToken: Boolean(byId("cfg-clear-godot-token")?.checked),
    memoryToken: byId("cfg-mem-token").value.trim(),
    humanToolToken: byId("cfg-ht-token").value.trim(),
    clearMemoryToken: byId("cfg-clear-mem").checked,
    clearHumanToolToken: byId("cfg-clear-ht").checked,
  };
}

function clearTokenInputs() {
  byId("cfg-mem-token").value = "";
  byId("cfg-ht-token").value = "";
  byId("cfg-clear-mem").checked = false;
  byId("cfg-clear-ht").checked = false;
  if (byId("cfg-godot-token")) byId("cfg-godot-token").value = "";
  if (byId("cfg-clear-godot-token")) byId("cfg-clear-godot-token").checked = false;
}

async function loadAgents() {
  const grid = byId("agent-grid");
  grid.innerHTML = '<div class="muted-text">正在读取 VCP 角色列表…</div>';
  try {
    const data = await api("/api/agents");
    cachedAgents = data.agents || [];
    grid.innerHTML = "";
    if (!cachedAgents.length) {
      grid.innerHTML = '<div class="muted-text">未发现可用的 VCP Agent。</div>';
      return;
    }
    for (const agent of cachedAgents) {
      const card = document.createElement("div");
      card.className = "agent-item" + (agent.name === selectedAgentName ? " is-selected" : "");
      card.innerHTML = `
        <div class="item-title">
          <span>${escapeHtml(agent.name)}</span>
          <span class="pill pill-sm" data-tone="${agent.configured ? "info" : "muted"}">${agent.configured ? "已导入" : "原生txt"}</span>
        </div>
        <div class="item-sub">${escapeHtml(agent.title || "VCP Agent")} · 署名：${escapeHtml(agent.maid || agent.name)}</div>
        <div class="tag-row">
          ${(agent.diaries || []).slice(0, 4).map((d) => `<span class="mini-tag">${escapeHtml(d)}</span>`).join("")}
        </div>
      `;
      card.addEventListener("click", () => previewAgent(agent.name));
      grid.append(card);
    }
  } catch (err) {
    grid.innerHTML = `<div class="muted-text">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

async function previewAgent(name) {
  selectedAgentName = name;
  for (const el of document.querySelectorAll(".agent-item")) {
    el.classList.toggle("is-selected", el.querySelector(".item-title span")?.textContent === name);
  }
  byId("preview-agent-title").textContent = `${name} · 正在加载…`;
  byId("preview-agent-body").innerHTML = '<p class="muted-text">正在读取清洗人设与 OneRing 跨端流水…</p>';
  try {
    const data = await api("/api/agents/preview", {
      method: "POST",
      body: JSON.stringify({ agentName: name, includeOneRing: true }),
    });
    const ag = data.agent || {};
    byId("preview-agent-title").textContent = `${ag.name || name}（${ag.title || "VCP Agent"}）`;
    byId("preview-agent-maid").textContent = `署名：${ag.maid || name}`;
    const setDefaultBtn = byId("btn-set-default-agent");
    if (setDefaultBtn) {
      setDefaultBtn.hidden = false;
      const curDefault = currentState?.vcp?.activeAgent || currentState?.config?.defaultAgent || "";
      setDefaultBtn.textContent = curDefault === (ag.name || name) ? "当前网页默认角色 ✓" : "设为网页默认角色";
      setDefaultBtn.dataset.agentName = ag.name || name;
    }

    const oneRingMsgs = Array.isArray(data.oneRing?.messages) ? data.oneRing.messages : [];
    const memoSummary = data.oneRing?.memo?.summary || "";
    const sections = [];
    sections.push(`<p><strong>默认日记本：</strong>${escapeHtml((ag.diaries || []).join("、") || "无")}</p>`);
    if (memoSummary) {
      sections.push(`<h4>OneRingMemo 短期摘要</h4><pre class="preview-pre">${escapeHtml(memoSummary)}</pre>`);
    }
    if (oneRingMsgs.length) {
      const lines = oneRingMsgs.map((m) => `[${m.timestamp || ""}] ${m.senderName || m.role}@${m.frontendSource || "VCP"}: ${String(m.content || "").slice(0, 180)}`).join("\n");
      sections.push(`<h4>最近 ${oneRingMsgs.length} 条 OneRing 跨端流水</h4><pre class="preview-pre mono">${escapeHtml(lines)}</pre>`);
    } else if (data.oneRingError) {
      sections.push(`<p class="muted-text">OneRing 读取提示：${escapeHtml(data.oneRingError)}</p>`);
    }
    sections.push(`<h4>清洗后人设预览（供网页端 Gemini 使用）</h4><pre class="preview-pre">${escapeHtml(data.persona || "(无内容)")}</pre>`);
    byId("preview-agent-body").innerHTML = sections.join("");
  } catch (err) {
    byId("preview-agent-title").textContent = `${name} · 加载失败`;
    byId("preview-agent-body").innerHTML = `<p class="muted-text">${escapeHtml(err.message)}</p>`;
  }
}

async function loadTools() {
  const listEl = byId("tool-list");
  const kw = encodeURIComponent(byId("tool-search").value.trim());
  const ptype = encodeURIComponent(byId("tool-type").value);
  const orig = encodeURIComponent(byId("tool-origin")?.value || "all");
  try {
    const data = await api(`/api/tools?keyword=${kw}&pluginType=${ptype}&origin=${orig}`);
    cachedTools = data.tools || [];
    listEl.innerHTML = "";
    if (!cachedTools.length) {
      listEl.innerHTML = '<div class="muted-text">未匹配到任何 VCP 插件。</div>';
      return;
    }
    for (const tool of cachedTools) {
      const item = document.createElement("div");
      item.className = "tool-item" + (tool.name === selectedToolName ? " is-selected" : "");
      const distBadge = tool.requiresVcpChat
        ? '<span class="pill pill-sm" data-tone="info">VCPChat 分布式</span>'
        : "";
      item.innerHTML = `
        <div class="item-title">
          <span class="mono">${escapeHtml(tool.name)}</span>
          <span>${distBadge}<span class="pill pill-sm" data-tone="muted">${escapeHtml(tool.pluginType || "tool")}</span></span>
        </div>
        <div class="item-sub">${escapeHtml(tool.displayName || "")}</div>
        <div class="item-sub">${escapeHtml((tool.summary || "").slice(0, 72))}</div>
      `;
      item.addEventListener("click", () => selectTool(tool.name));
      listEl.append(item);
    }
  } catch (err) {
    listEl.innerHTML = `<div class="muted-text">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

async function selectTool(name) {
  selectedToolName = name;
  byId("test-tool-name").value = name;
  for (const el of document.querySelectorAll(".tool-item")) {
    el.classList.toggle("is-selected", el.querySelector(".item-title span")?.textContent === name);
  }
  byId("td-title").textContent = `${name} · 加载中…`;
  try {
    const detail = await api(`/api/tools/${encodeURIComponent(name)}`);
    byId("td-title").textContent = `${detail.displayName || detail.name} (${detail.name})`;
    byId("td-type").textContent = detail.requiresVcpChat
      ? `${detail.pluginType || "tool"} · 需 VCPChat 在线`
      : (detail.pluginType || "tool");
    const cmds = Array.isArray(detail.commands) ? detail.commands : [];
    const html = [
      `<p>${escapeHtml(detail.description || "无描述")}</p>`,
      ...cmds.map((c) => {
        const params = (c.parameters || []).map((p) => `- ${p.name} (${p.type || "any"}${p.required ? ", 必需" : ""}): ${p.description || ""}`).join("\n");
        return `
          <h4>命令：<code>${escapeHtml(c.commandIdentifier || c.command || "default")}</code></h4>
          <p>${escapeHtml(c.description || "")}</p>
          ${params ? `<pre class="preview-pre mono">${escapeHtml(params)}</pre>` : ""}
          ${c.example ? `<pre class="preview-pre mono">${escapeHtml(c.example)}</pre>` : ""}
        `;
      }),
    ];
    byId("td-body").innerHTML = html.join("");
  } catch (err) {
    byId("td-title").textContent = `${name} · 加载失败`;
    byId("td-body").innerHTML = `<p class="muted-text">${escapeHtml(err.message)}</p>`;
  }
}

function formatJsonBlock(val) {
  if (val === null || val === undefined || val === "") return "";
  if (typeof val === "string") return val;
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function renderCallLogItem(row, index) {
  const rowKey = row.id || `row-${index}`;
  const hasDetail = row.arguments !== null && row.arguments !== undefined
    || row.result !== null && row.result !== undefined
    || Boolean(row.error)
    || Boolean(row.recordId)
    || Boolean(row.traceId)
    || Boolean(row.attempts?.length)
    || Boolean(row.phaseTimings);
  const isExpanded = expandedLogIds.has(rowKey);
  const durText = typeof row.durationMs === "number" ? `${row.durationMs} ms` : "—";
  const statusLabel = row.status === "success" ? "成功" : (row.status === "failure" ? "失败" : (row.status === "running" ? "运行中" : row.level));
  const summaryParts = [];
  if (row.caller && row.source !== "console") summaryParts.push(`[${row.caller}]`);
  if (row.targetDevice) summaryParts.push(`@${row.targetDevice}`);
  if (row.retryCount > 0) summaryParts.push(`重试${row.retryCount}`);
  if (row.summary) summaryParts.push(row.summary);
  if (row.recordId && !String(row.summary || "").includes(row.recordId)) summaryParts.push(row.recordId);

  let detailHtml = "";
  if (hasDetail && isExpanded) {
    const isLazyLoading = row.source === "tcr" && row.recordId && !row.detailLoaded && tcrLoadingIds.has(row.recordId);
    const argsText = isLazyLoading ? "正在从 VCP 审计库按需加载完整参数…" : formatJsonBlock(row.arguments);
    const resultText = isLazyLoading
      ? "正在按需加载完整返回值…"
      : (row.error ? `错误${row.errorType ? `(${row.errorType})` : ""}：${row.error}\n${formatJsonBlock(row.result)}` : formatJsonBlock(row.result));
    const metaTags = [];
    if (row.traceId) metaTags.push(`追踪：${row.traceId}`);
    if (row.caller) metaTags.push(`调用方：${row.caller}`);
    if (row.targetDevice) metaTags.push(`设备：${row.targetDevice}${row.deviceSource ? ` (${row.deviceSource})` : ""}`);
    if (row.transport) metaTags.push(`通道：${row.transport}`);
    if (row.retryCount > 0) metaTags.push(`重试：${row.retryCount} 次`);
    if (row.argSizeBytes) metaTags.push(`入参：${formatBytes(row.argSizeBytes)}`);
    if (row.resultSizeBytes) metaTags.push(`返回：${formatBytes(row.resultSizeBytes)}`);
    if (row.recordId) metaTags.push(`TCR：${row.recordId}`);
    if (row.phaseTimings && Object.keys(row.phaseTimings).length) {
      metaTags.push(`分段：${Object.entries(row.phaseTimings).map(([k, v]) => `${k}=${v}ms`).join(", ")}`);
    }
    const attemptsHtml = Array.isArray(row.attempts) && row.attempts.length
      ? `<div class="log-detail-box log-attempts-box"><h5>下游请求轨迹 (${row.attempts.length})</h5><pre class="mono">${escapeHtml(formatJsonBlock(row.attempts))}</pre></div>`
      : "";
    detailHtml = `
      <div class="log-detail">
        <div class="log-detail-meta">
          <span class="mono">${escapeHtml(metaTags.join(" · ") || "—")}</span>
          <button type="button" class="btn btn-secondary btn-sm btn-copy-one" data-idx="${index}">复制本条 JSON</button>
        </div>
        <div class="log-detail-grid">
          <div class="log-detail-box">
            <h5>入参 / 事件详情</h5>
            <pre class="mono">${escapeHtml(argsText || "(无)")}</pre>
          </div>
          <div class="log-detail-box">
            <h5>返回值 / 错误</h5>
            <pre class="mono">${escapeHtml(resultText || "(无)")}</pre>
          </div>
        </div>
        ${attemptsHtml}
      </div>
    `;
  }

  return `
    <div class="log-item ${hasDetail ? "has-detail" : ""}" data-log-key="${escapeHtml(rowKey)}" data-idx="${index}">
      <div class="log-summary" title="${hasDetail ? "点击展开/收起调用详情" : ""}">
        <span class="log-time mono">${escapeHtml(row.time || "—")}</span>
        <span class="log-src" data-src="${escapeHtml(row.source || "console")}">${escapeHtml(row.sourceLabel || row.source || "日志")}</span>
        <span class="log-lvl" data-lvl="${escapeHtml(row.level || "info")}">${escapeHtml(statusLabel)}</span>
        <span class="log-tool mono">${escapeHtml(row.toolName || "—")}</span>
        <span class="log-dur mono">${escapeHtml(durText)}</span>
        <span class="log-msg">${escapeHtml(summaryParts.join(" · ") || "—")}</span>
      </div>
      ${detailHtml}
    </div>
  `;
}

async function refreshLogs(silent = true) {
  try {
    const search = encodeURIComponent(byId("log-search")?.value.trim() || "");
    const status = encodeURIComponent(byId("log-status")?.value || "all");
    const level = encodeURIComponent(byId("log-level")?.value || "all");
    const limit = encodeURIComponent(byId("log-limit")?.value || "100");
    const src = activeLogSource || "all";
    const data = await api(`/api/call-logs?source=${encodeURIComponent(src)}&status=${status}&level=${level}&search=${search}&limit=${limit}`);

    const counts = data.counts || {};
    if (src === "all" || src === "tcr") {
      lastKnownTcrTotal = Number(counts.tcrTotal || counts.tcr || 0);
    }
    const mcpCnt = Number(counts.mcp || 0);
    const evtCnt = Number(counts.event || 0);
    const conCnt = Number(counts.console || 0);
    const allTotal = mcpCnt + evtCnt + conCnt + lastKnownTcrTotal;
    byId("nav-log-count").textContent = String(allTotal);
    if (byId("cnt-all")) byId("cnt-all").textContent = String(allTotal);
    if (byId("cnt-tcr")) byId("cnt-tcr").textContent = String(lastKnownTcrTotal);
    if (byId("cnt-mcp")) byId("cnt-mcp").textContent = String(mcpCnt);
    if (byId("cnt-event")) byId("cnt-event").textContent = String(evtCnt);
    if (byId("cnt-console")) byId("cnt-console").textContent = String(conCnt);

    const hintEl = byId("log-tcr-hint");
    if (hintEl) {
      if (data.tcrError) {
        hintEl.hidden = false;
        hintEl.textContent = `VCPToolBox TCR 审计暂不可用（${data.tcrError}），当前展示本地 MCP 与控制台日志。`;
      } else {
        hintEl.hidden = true;
      }
    }

    lastCallLogs = (Array.isArray(data.logs) ? data.logs : []).map((row) => {
      if (row.source === "tcr" && row.recordId && tcrDetailCache.has(row.recordId)) {
        return tcrDetailCache.get(row.recordId);
      }
      return row;
    });
    const list = byId("log-list");
    list.innerHTML = lastCallLogs.map((row, idx) => renderCallLogItem(row, idx)).join("") || '<div class="muted-text">暂无符合条件的调用日志。</div>';
    const moreBar = byId("log-more-bar");
    if (moreBar) {
      moreBar.hidden = !(data.hasMore && Number(byId("log-limit")?.value || "100") < 400);
    }
  } catch (err) {
    if (!silent) {
      byId("log-list").innerHTML = `<div class="muted-text">加载调用日志失败：${escapeHtml(err.message)}</div>`;
      toast(`加载日志失败：${err.message}`, "error");
    }
  }
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

// 导航切换
for (const btn of document.querySelectorAll(".nav-item")) {
  btn.addEventListener("click", () => {
    const tab = btn.dataset.tab;
    activeTabName = tab;
    for (const item of document.querySelectorAll(".nav-item")) {
      item.classList.toggle("is-active", item.dataset.tab === tab);
    }
    for (const panel of document.querySelectorAll(".panel")) {
      panel.classList.toggle("is-active", panel.id === `tab-${tab}`);
    }
    if (tab === "agents" && !cachedAgents.length) loadAgents();
    if (tab === "devices") loadDevices();
    if (tab === "tools" && !cachedTools.length) loadTools();
    if (tab === "logs") refreshLogs(false);
  });
}

// 主题切换
byId("btn-theme-toggle").addEventListener("click", () => {
  const root = document.documentElement;
  const isDark = root.dataset.theme === "dark" || (!root.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
  root.dataset.theme = isDark ? "light" : "dark";
  localStorage.setItem("vcp-desktop-theme", root.dataset.theme);
});
const savedTheme = localStorage.getItem("vcp-desktop-theme");
if (savedTheme === "light" || savedTheme === "dark") {
  document.documentElement.dataset.theme = savedTheme;
}

// 总览控制按钮
byId("btn-refresh-all").addEventListener("click", () => refreshState(false));
byId("btn-ensure-online")?.addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/service/ensure-online", { method: "POST" }), "已自动启动服务并接通 Funnel。"));
byId("btn-svc-start").addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/service/start", { method: "POST" }), "VCP MCP 服务已启动。"));
byId("btn-svc-stop").addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/service/stop", { method: "POST" }), "VCP MCP 服务已停止。"));
byId("btn-svc-restart").addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/service/restart", { method: "POST" }), "VCP MCP 服务已重启。"));
byId("btn-funnel-on").addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/funnel/on", { method: "POST" }), "Tailscale Funnel 已开启。"));
byId("btn-funnel-off").addEventListener("click", (e) => runButtonAction(e.currentTarget, () => api("/api/funnel/off", { method: "POST" }), "已关闭当前挂载路径的 Funnel。"));

const copyHandler = (e) => runButtonAction(e.currentTarget, () => api("/api/url/copy", { method: "POST" }), "完整 Gemini 连接地址已复制到剪贴板。");
byId("btn-copy-url").addEventListener("click", copyHandler);
byId("btn-copy-url-top").addEventListener("click", copyHandler);

byId("btn-rotate-key").addEventListener("click", (e) => {
  if (!confirm("确定要轮换 64 位端点密钥吗？轮换后旧的连接地址将立即失效，需要在 Gemini 网页端重新粘贴新地址。")) return;
  runButtonAction(e.currentTarget, () => api("/api/key/rotate", { method: "POST" }), "已生成新密钥，请重新复制连接地址。");
});

// 配置表单
byId("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const btn = byId("btn-save-config");
  await runButtonAction(btn, async () => {
    const res = await api("/api/config", { method: "POST", body: JSON.stringify(readConfigPayload()) });
    clearTokenInputs();
    return res;
  }, "配置已保存（端口或挂载路径改动需重启服务生效）。");
});

byId("btn-save-restart").addEventListener("click", async (e) => {
  await runButtonAction(e.currentTarget, async () => {
    await api("/api/config", { method: "POST", body: JSON.stringify(readConfigPayload()) });
    clearTokenInputs();
    return await api("/api/service/restart", { method: "POST" });
  }, "配置已保存并重启 VCP MCP 服务。");
});

byId("btn-open-config-dir")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/config/open-dir", { method: "POST" });
    toast(`已打开目录：${res.path}`, "success");
  } catch (err) {
    toast(err.message, "error");
  }
});

// Godot 远程探测按钮
byId("btn-test-godot-status")?.addEventListener("click", async () => {
  const out = byId("godot-probe-output");
  if (out) {
    out.hidden = false;
    out.textContent = "正在探测目标电脑上的 Godot 状态…";
  }
  try {
    const dev = encodeURIComponent(byId("cfg-godot-device")?.value.trim() || "");
    const proj = encodeURIComponent(byId("cfg-godot-project")?.value.trim() || "");
    const tr = encodeURIComponent(byId("cfg-godot-transport")?.value || "");
    const res = await api(`/api/godot/status?targetDevice=${dev}&projectPath=${proj}&transport=${tr}`);
    if (out) out.textContent = JSON.stringify(res, null, 2);
    toast(res.godotFound ? `探测成功：Godot ${res.godotVersion || "已就绪"}` : "未在目标电脑探测到 Godot 可执行文件。", res.godotFound ? "success" : "warn");
  } catch (err) {
    if (out) out.textContent = `探测失败：${err.message}`;
    toast(`Godot 探测失败：${err.message}`, "error");
  }
});

byId("btn-test-godot-projects")?.addEventListener("click", async () => {
  const out = byId("godot-probe-output");
  if (out) {
    out.hidden = false;
    out.textContent = "正在扫描目标电脑上的 Godot 工程…";
  }
  try {
    const res = await api("/api/godot/projects", {
      method: "POST",
      body: JSON.stringify({
        rootDir: byId("cfg-godot-root")?.value.trim() || "",
        targetDevice: byId("cfg-godot-device")?.value.trim() || "",
        transport: byId("cfg-godot-transport")?.value || "",
      }),
    });
    if (out) out.textContent = JSON.stringify(res, null, 2);
    toast(`扫描完成，发现 ${res.count || 0} 个 Godot 工程。`, "success");
  } catch (err) {
    if (out) out.textContent = `扫描失败：${err.message}`;
    toast(`扫描失败：${err.message}`, "error");
  }
});

byId("btn-exit-console")?.addEventListener("click", async () => {
  const stopSvc = currentState?.service?.running
    ? confirm("检测到本控制中心正在托管 VCP MCP 服务，是否连同停止 MCP 服务并退出控制中心？\n（取消则取消本次退出）")
    : confirm("确定要退出 VCP Gemini Bridge 桌面控制中心吗？");
  if (!stopSvc) return;
  try {
    await api("/api/console/exit", {
      method: "POST",
      body: JSON.stringify({ stopService: Boolean(currentState?.service?.running) }),
    });
    toast("控制中心正在安全退出…", "info");
    setTimeout(() => window.close(), 350);
  } catch (err) {
    toast(err.message, "error");
  }
});

// 角色 & 工具
byId("btn-reload-agents").addEventListener("click", () => loadAgents());
byId("btn-set-default-agent")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const agentName = btn.dataset.agentName || selectedAgentName;
  if (!agentName) return;
  await runButtonAction(btn, () => api("/api/config", {
    method: "POST",
    body: JSON.stringify({ defaultAgent: agentName }),
  }), `已将「${agentName}」设为网页端默认记忆召唤角色。`);
  btn.textContent = "当前网页默认角色 ✓";
});
let searchTimer;
byId("tool-search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadTools, 180);
});
byId("tool-type").addEventListener("change", () => loadTools());
byId("tool-origin")?.addEventListener("change", () => loadTools());

for (const btn of document.querySelectorAll("[data-preset]")) {
  btn.addEventListener("click", () => {
    if (btn.dataset.preset === "calc") {
      byId("test-tool-name").value = "SciCalculator";
      byId("test-tool-args").value = JSON.stringify({ expression: "sqrt(144) + 7" }, null, 2);
    } else if (btn.dataset.preset === "onering") {
      byId("test-tool-name").value = "AntigravityBridge";
      byId("test-tool-args").value = JSON.stringify({ command: "list" }, null, 2);
    }
  });
}

byId("btn-run-tool-test").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const toolName = byId("test-tool-name").value.trim();
  let parsedArgs;
  try {
    parsedArgs = JSON.parse(byId("test-tool-args").value || "{}");
  } catch {
    toast("参数 JSON 格式无效，请检查语法。", "error");
    return;
  }
  btn.disabled = true;
  byId("test-tool-output").textContent = "正在通过 HumanTool 执行…";
  try {
    const res = await api("/api/tools/test", {
      method: "POST",
      body: JSON.stringify({ toolName, arguments: parsedArgs }),
    });
    byId("test-elapsed").textContent = `耗时 ${res.elapsedMs} ms`;
    byId("test-tool-output").textContent = JSON.stringify(res.result, null, 2);
    toast(`工具 ${toolName} 调用成功。`, "success");
    await refreshLogs();
  } catch (err) {
    byId("test-tool-output").textContent = `调用失败：\n${err.message}`;
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
});

// 日志筛选、展开详情与操作
for (const tabBtn of document.querySelectorAll(".source-tab")) {
  tabBtn.addEventListener("click", () => {
    activeLogSource = tabBtn.dataset.source || "all";
    for (const b of document.querySelectorAll(".source-tab")) {
      b.classList.toggle("is-active", b === tabBtn);
    }
    refreshLogs(false);
  });
}

let logSearchTimer;
byId("log-search").addEventListener("input", () => {
  clearTimeout(logSearchTimer);
  logSearchTimer = setTimeout(() => refreshLogs(false), 220);
});
byId("log-status").addEventListener("change", () => refreshLogs(false));
byId("log-level")?.addEventListener("change", () => refreshLogs(false));
byId("log-limit").addEventListener("change", () => refreshLogs(false));
byId("btn-export-logs")?.addEventListener("click", async () => {
  try {
    const search = encodeURIComponent(byId("log-search")?.value.trim() || "");
    const status = encodeURIComponent(byId("log-status")?.value || "all");
    const level = encodeURIComponent(byId("log-level")?.value || "all");
    const src = encodeURIComponent(activeLogSource || "all");
    const res = await fetch(`/api/logs/export?source=${src}&status=${status}&level=${level}&search=${search}`, {
      headers: { "X-Desktop-Token": DESKTOP_TOKEN },
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `vcp-gemini-bridge-logs-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.jsonl`;
    document.body.append(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast("已导出过滤后的脱敏 JSONL 日志。", "success");
  } catch (err) {
    toast(`导出失败：${err.message}`, "error");
  }
});

byId("log-list").addEventListener("click", async (event) => {
  const copyBtn = event.target.closest(".btn-copy-one");
  if (copyBtn) {
    event.stopPropagation();
    const row = lastCallLogs[Number(copyBtn.dataset.idx)];
    if (row) {
      try {
        await navigator.clipboard.writeText(JSON.stringify(row, null, 2));
        toast("单条调用详情 JSON 已复制。", "success");
      } catch {
        toast("剪贴板复制失败。", "error");
      }
    }
    return;
  }
  const summaryEl = event.target.closest(".log-summary");
  if (!summaryEl) return;
  const itemEl = summaryEl.closest(".log-item");
  if (!itemEl || !itemEl.classList.contains("has-detail")) return;
  const key = itemEl.dataset.logKey;
  const idx = Number(itemEl.dataset.idx);
  if (!key) return;
  const willExpand = !expandedLogIds.has(key);
  if (willExpand) {
    expandedLogIds.add(key);
  } else {
    expandedLogIds.delete(key);
  }
  const row = lastCallLogs[idx];
  if (willExpand && row && row.source === "tcr" && row.recordId && !row.detailLoaded && !tcrLoadingIds.has(row.recordId)) {
    const recId = row.recordId;
    tcrLoadingIds.add(recId);
    byId("log-list").innerHTML = lastCallLogs.map((r, i) => renderCallLogItem(r, i)).join("");
    try {
      const detailRes = await api(`/api/tcr/${encodeURIComponent(recId)}`);
      if (detailRes?.item) {
        if (tcrDetailCache.size >= 120) tcrDetailCache.clear();
        tcrDetailCache.set(recId, detailRes.item);
        const targetIdx = lastCallLogs.findIndex((r) => r.recordId === recId);
        if (targetIdx >= 0) lastCallLogs[targetIdx] = detailRes.item;
      }
    } catch (err) {
      toast(`加载完整审计详情失败：${err.message}`, "error");
    } finally {
      tcrLoadingIds.delete(recId);
      byId("log-list").innerHTML = lastCallLogs.map((r, i) => renderCallLogItem(r, i)).join("");
    }
    return;
  }
  const list = byId("log-list");
  list.innerHTML = lastCallLogs.map((r, i) => renderCallLogItem(r, i)).join("");
});

byId("btn-refresh-logs").addEventListener("click", () => refreshLogs(false));
byId("btn-load-more-logs")?.addEventListener("click", () => {
  const limitEl = byId("log-limit");
  if (!limitEl) return;
  const cur = Number(limitEl.value || 100);
  limitEl.value = cur < 200 ? "200" : "400";
  refreshLogs(false);
});
byId("btn-clear-logs").addEventListener("click", async () => {
  await api("/api/logs/clear", {
    method: "POST",
    body: JSON.stringify({ scope: "all_local", source: activeLogSource }),
  });
  expandedLogIds.clear();
  await refreshLogs();
  toast("已清空本地控制台与 MCP 调用日志（VCPToolBox 数据库审计记录只读保留）。", "success");
});
byId("btn-copy-logs").addEventListener("click", async () => {
  const text = [...document.querySelectorAll(".log-summary")].map((r) => r.textContent.replace(/\s+/g, " ").trim()).join("\n");
  try {
    await navigator.clipboard.writeText(text);
    toast("日志列表已复制到剪贴板。", "success");
  } catch {
    toast("剪贴板复制失败。", "error");
  }
});

// 初始化加载与低频日志同步
refreshState(true);
loadDevices();
refreshLogs();
setInterval(() => {
  if (!document.hidden && activeTabName === "logs" && byId("log-auto-refresh")?.checked) {
    refreshLogs();
  }
}, 5000);

// === 设备集群与会话设备锁 ===
let defaultTargetDevice = "";

async function loadDevices() {
  const grid = byId("device-grid");
  if (!grid) return;
  try {
    const data = await api("/api/devices");
    cachedDevices = data.devices || [];
    defaultTargetDevice = data.defaultTargetDevice || "";
    const onlineCnt = data.onlineCount;
    const badge = byId("nav-device-count");
    if (badge) badge.textContent = onlineCnt === null || onlineCnt === undefined ? String(cachedDevices.length) : `${onlineCnt}`;
    const srcBadge = byId("device-source-badge");
    if (srcBadge) {
      srcBadge.textContent = data.source === "shadow-distributed-router" ? "实时路由器" : "本地别名表（待重载）";
      srcBadge.dataset.tone = data.source === "shadow-distributed-router" ? "success" : "warn";
    }
    const hint = byId("device-default-hint");
    if (hint) {
      hint.textContent = defaultTargetDevice
        ? `全局默认目标电脑：${defaultTargetDevice}（对话未单独加锁时自动定向此电脑）。`
        : "全局默认目标电脑：未设置（未锁定时按路由规则自动决策）。";
    }
    renderDeviceLocks(data.sessionLocks || []);
    if (!cachedDevices.length) {
      grid.innerHTML = '<div class="card"><p class="muted-text">暂未发现已登记或在线的 VCPChat 分布式电脑。请确认目标电脑已开启 VCPChat 并配置了唯一 ServerName。</p></div>';
      return;
    }
    grid.innerHTML = cachedDevices
      .map((d) => {
        const aliases = (d.friendlyNames || [d.serverName]).join(" / ");
        const ips = (d.lastKnownIPs || []).slice(0, 3).join(", ") || "无 IP 记录";
        const tone = d.online === true ? "success" : d.online === false ? "muted" : "warn";
        const stateText = d.online === true ? "在线" : d.online === false ? "离线" : "未知";
        const activeCls = d.serverName === selectedDeviceName ? "is-selected" : "";
        const isDef = defaultTargetDevice && (d.serverName === defaultTargetDevice || (d.friendlyNames || []).includes(defaultTargetDevice));
        const defTag = isDef ? '<span class="pill" data-tone="info">默认</span>' : "";
        const disTag = d.enabled === false ? '<span class="pill" data-tone="danger">已停用</span>' : "";
        return `<article class="card device-card ${activeCls}" data-server-name="${escapeHtml(d.serverName)}">
          <div class="card-head">
            <h3>${escapeHtml(d.serverName)}</h3>
            <div class="btn-row">${defTag}${disTag}<span class="pill" data-tone="${tone}">${stateText}</span></div>
          </div>
          <div class="muted-text">别名：${escapeHtml(aliases)}</div>
          <div class="muted-text mono">${escapeHtml(ips)}</div>
          <div class="muted-text">工具：${Number(d.toolCount || 0)} 个${d.note ? " · " + escapeHtml(d.note) : ""}</div>
        </article>`;
      })
      .join("");
    if (selectedDeviceName) {
      const stillThere = cachedDevices.find((x) => x.serverName === selectedDeviceName);
      if (stillThere) openDeviceEditor(stillThere);
    }
  } catch (err) {
    toast(`加载设备列表失败：${err.message}`, "error");
  }
}

function renderDeviceLocks(locks) {
  const box = byId("device-locks-list");
  if (!box) return;
  if (!locks.length) {
    box.innerHTML = '<div class="muted-text">当前无活跃会话设备锁。</div>';
    return;
  }
  box.innerHTML = locks
    .map(
      (lk) => `<div class="lock-row">
        <div>
          <span class="mono">${escapeHtml(lk.lockKey)}</span>
          <span class="muted-text"> → </span>
          <strong>${escapeHtml(lk.device)}</strong>
          <span class="muted-text">（${escapeHtml(lk.lockedAt || "")}）</span>
        </div>
        <button class="btn btn-secondary btn-sm btn-unlock-one" type="button" data-lock-key="${escapeHtml(lk.lockKey)}">解锁</button>
      </div>`
    )
    .join("");
}

function openDeviceEditor(dev) {
  selectedDeviceName = dev.serverName;
  for (const el of document.querySelectorAll(".device-card")) {
    el.classList.toggle("is-selected", el.dataset.serverName === selectedDeviceName);
  }
  byId("dev-editor-title").textContent = dev.serverName;
  const st = byId("dev-editor-status");
  st.textContent = dev.online === true ? "在线" : dev.online === false ? "离线" : "未知";
  st.dataset.tone = dev.online === true ? "success" : dev.online === false ? "muted" : "warn";
  byId("dev-editor-empty").hidden = true;
  byId("device-edit-form").hidden = false;
  byId("btn-set-default-device").hidden = false;
  byId("dev-edit-server-name").value = dev.serverName;
  byId("dev-edit-aliases").value = (dev.friendlyNames || [dev.serverName]).join(", ");
  byId("dev-edit-note").value = dev.note || "";
  byId("dev-edit-denied").value = (dev.deniedTools || []).join(", ");
  byId("dev-edit-allowed").value = (dev.allowedTools || []).join(", ");
  byId("dev-edit-enabled").checked = dev.enabled !== false;
  const tools = dev.tools || [];
  byId("dev-edit-tools").textContent = tools.length ? `已注册工具（${tools.length}）：${tools.join(", ")}` : "当前离线或暂无已上报工具列表。";
}

byId("device-grid")?.addEventListener("click", (event) => {
  const card = event.target.closest(".device-card");
  if (!card) return;
  const dev = cachedDevices.find((d) => d.serverName === card.dataset.serverName);
  if (dev) openDeviceEditor(dev);
});

byId("device-locks-list")?.addEventListener("click", async (event) => {
  const btn = event.target.closest(".btn-unlock-one");
  if (!btn) return;
  try {
    await api("/api/devices/lock", {
      method: "POST",
      body: JSON.stringify({ action: "unlock", lockKey: btn.dataset.lockKey || "default" }),
    });
    toast(`已解除会话锁 ${btn.dataset.lockKey}`, "success");
    await loadDevices();
  } catch (err) {
    toast(`解锁失败：${err.message}`, "error");
  }
});

byId("btn-reload-devices")?.addEventListener("click", () => loadDevices());

byId("btn-cleanup-devices")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/devices/cleanup", { method: "POST" });
    toast(`已清理 ${res.removedCount || 0} 条离线 dist-* 僵尸条目。`, "success");
    await loadDevices();
  } catch (err) {
    toast(`清理失败：${err.message}`, "error");
  }
});

byId("btn-clear-all-locks")?.addEventListener("click", async () => {
  try {
    await api("/api/devices/lock", {
      method: "POST",
      body: JSON.stringify({ action: "unlock", lockKey: "all" }),
    });
    toast("已清空全部会话设备锁。", "success");
    await loadDevices();
  } catch (err) {
    toast(`清空失败：${err.message}`, "error");
  }
});

byId("btn-set-default-device")?.addEventListener("click", async () => {
  if (!selectedDeviceName) return;
  try {
    await api("/api/config", {
      method: "POST",
      body: JSON.stringify({ defaultTargetDevice: selectedDeviceName }),
    });
    toast(`已将全局默认目标电脑设为「${selectedDeviceName}」`, "success");
    await loadDevices();
  } catch (err) {
    toast(`设置失败：${err.message}`, "error");
  }
});

byId("btn-lock-default-to-device")?.addEventListener("click", async () => {
  if (!selectedDeviceName) return;
  try {
    const res = await api("/api/devices/lock", {
      method: "POST",
      body: JSON.stringify({ action: "lock", device: selectedDeviceName, lockKey: "default" }),
    });
    toast(res.message || `已锁定默认会话到 ${selectedDeviceName}`, "success");
    await loadDevices();
  } catch (err) {
    toast(`锁定失败：${err.message}`, "error");
  }
});

byId("device-edit-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const splitList = (val) => String(val || "").split(/[,，\n]/).map((s) => s.trim()).filter(Boolean);
  try {
    await api("/api/devices/update", {
      method: "POST",
      body: JSON.stringify({
        serverName: byId("dev-edit-server-name").value,
        friendlyNames: splitList(byId("dev-edit-aliases").value),
        note: byId("dev-edit-note").value.trim(),
        deniedTools: splitList(byId("dev-edit-denied").value),
        allowedTools: splitList(byId("dev-edit-allowed").value),
        enabled: byId("dev-edit-enabled").checked,
      }),
    });
    toast("设备配置已保存并热生效。", "success");
    await loadDevices();
  } catch (err) {
    toast(`保存失败：${err.message}`, "error");
  }
});

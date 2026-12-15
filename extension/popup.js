"use strict";

const browser = globalThis.browser ?? chrome;
const hostName = "com.vcp_gemini_tailscale.mcp";
const DEFAULT_CONNECTOR_NAME = "VCP Gemini Bridge";
const successMessages = {
  status: "状态已刷新。",
  start: "VCP MCP 服务已启动。",
  stop: "VCP MCP 服务已停止。",
  copy_url: "连接地址已复制。",
  funnel_on: "Funnel 已开启。",
  funnel_off: "Funnel 已关闭。",
  ensure_online: "已启动服务并尝试接通 Funnel。",
};
const actions = Object.keys(successMessages);
const byId = (id) => document.getElementById(id);

const mountInput = byId("mount-path");
const connectorInput = byId("connector");
const memoryAgentInput = byId("memory-agent");
const memoryModeSelect = byId("memory-mode");
const autoMentionInput = byId("auto-mention");
const autoSyncOneRingInput = byId("auto-sync-onering");
const injectPersonaInput = byId("inject-persona");
const showCapsuleInput = byId("show-capsule");
const autoInput = byId("auto");
const autoAllInput = byId("auto-all");
const saveButton = byId("save-consent");
const statusButton = byId("status");
const copyButton = byId("copy_url");
const copyLabel = byId("copy-url-label");
const hostMessage = byId("host-message");
const consentMessage = byId("consent-message");
const runningCard = byId("running-card");
const funnelCard = byId("funnel-card");
const activeMountEl = byId("active-mount");
const vcpScaleEl = byId("vcp-scale");
const consentBadge = byId("consent-badge");

let busy = false;
let serviceState = {};
let copyResetTimer;

function setMessage(element, text, tone = "info") {
  element.textContent = text;
  if (text) element.dataset.tone = tone;
  else delete element.dataset.tone;
}

function setPill(id, val) {
  const el = byId(id);
  if (!el) return;
  el.dataset.ok = val === true ? "true" : val === false ? "false" : "unknown";
}

function setConsentBadge(enabled) {
  consentBadge.textContent = enabled ? "自动授权开" : "手动确认";
  consentBadge.dataset.consent = enabled ? "on" : "off";
}

function flashCopied() {
  clearTimeout(copyResetTimer);
  copyButton.classList.add("is-copied");
  copyLabel.textContent = "已复制到剪贴板";
  copyResetTimer = setTimeout(() => {
    copyButton.classList.remove("is-copied");
    copyLabel.textContent = "复制 Gemini 连接地址";
  }, 1800);
}

async function requestHost(action, options = {}) {
  let reply;
  try {
    reply = await browser.runtime.sendNativeMessage(hostName, { action, ...options });
  } catch (error) {
    throw new Error(`无法连接本机宿主。请检查扩展 ID 与宿主注册。\n${error.message}`);
  }
  if (reply?.ok !== true) throw new Error(reply?.message || "本机宿主返回错误或无效响应。");
  return reply;
}

function showState(state) {
  serviceState = state || {};
  const runningEl = byId("running");
  if (state.running === true) {
    runningEl.textContent = state.desktopManaged ? `运行中 (${state.activePort || 8770})` : "运行中";
  } else {
    runningEl.textContent = state.running === false ? "已停止" : "未知";
  }
  runningCard.dataset.state = state.running === true ? "running" : state.running === false ? "stopped" : "unknown";

  byId("funnel").textContent = state.funnel === true ? "已开启" : state.funnel === false ? "已关闭" : "未知";
  funnelCard.dataset.state = state.funnel === true ? "on" : state.funnel === false ? "off" : "unknown";

  activeMountEl.textContent = state.mount_path || "/vcp";

  const vcp = state.vcp || {};
  const health = vcp.health || {};
  setPill("pill-memory", health.memoryApi);
  setPill("pill-humantool", health.humanTool);
  setPill("pill-bridge", health.antigravityBridge);
  setPill("pill-pf", health.projectForge);

  if (typeof vcp.agentCount === "number") {
    const active = vcp.activeAgent || "未选";
    vcpScaleEl.textContent = `${active} · ${vcp.agentCount} 角色 · ${vcp.callablePluginCount ?? 0} 工具`;
  } else {
    vcpScaleEl.textContent = vcp.error ? "配置异常" : "未知";
  }
}

function updateControls() {
  for (const action of actions) {
    const el = byId(action);
    if (el) el.disabled = busy;
  }
  const desktopManaged = Boolean(serviceState.desktopManaged);
  byId("start").disabled ||= serviceState.running === true;
  byId("stop").disabled ||= serviceState.running === false || desktopManaged;
  byId("copy_url").disabled ||= serviceState.running === false;
  byId("funnel_on").disabled ||= serviceState.running === false || serviceState.funnel === true || desktopManaged;
  byId("funnel_off").disabled ||= serviceState.funnel === false || desktopManaged;
  byId("ensure_online").disabled ||= serviceState.running === true && serviceState.funnel === true;
  mountInput.disabled = busy || serviceState.running === true;
}

async function runAction(action, extraOptions = {}, initialize = false) {
  if (busy) return;
  busy = true;
  if (action === "status") statusButton.classList.add("is-spinning");
  updateControls();
  setMessage(hostMessage, "处理中…", "info");
  const messages = [];
  let hasError = false;
  const mountPath = mountInput.value.trim() || "/vcp";
  try {
    const reply = await requestHost(action, { mount_path: mountPath, ...extraOptions });
    if (action === "status") {
      showState(reply);
      if (initialize && reply.mount_path) mountInput.value = reply.mount_path;
    }
    if (action === "copy_url") flashCopied();
    messages.push(action === "status" && reply.message ? reply.message : successMessages[action]);
  } catch (error) {
    hasError = true;
    if (action === "status") showState({});
    messages.push(error.message);
  }
  if (action !== "status" && action !== "copy_url") {
    try {
      showState(await requestHost("status", { mount_path: mountPath }));
    } catch (error) {
      hasError = true;
      showState({});
      messages.push(`状态刷新失败。${error.message}`);
    }
  }
  setMessage(hostMessage, messages.join("\n"), hasError ? "error" : "success");
  busy = false;
  statusButton.classList.remove("is-spinning");
  updateControls();
}

byId("service-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runAction("start");
});

for (const action of actions.filter((item) => item !== "start")) {
  byId(action).addEventListener("click", () => runAction(action));
}

byId("consent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (saveButton.disabled) return;
  const connector = connectorInput.value.trim();
  const memoryAgent = memoryAgentInput.value.trim();
  const memoryMode = memoryModeSelect.value || "every_turn";
  const autoMention = autoMentionInput.checked;
  const autoSyncOneRing = autoSyncOneRingInput.checked;
  const injectPersonaOnStart = injectPersonaInput.checked;
  const showCapsule = showCapsuleInput.checked;
  if ((autoInput.checked || autoMention || showCapsule) && !connector) {
    setMessage(consentMessage, "启用自动挂载、快捷胶囊或自动确认前，请填写连接器名称。", "error");
    connectorInput.focus();
    return;
  }
  saveButton.disabled = true;
  connectorInput.disabled = true;
  memoryAgentInput.disabled = true;
  memoryModeSelect.disabled = true;
  autoMentionInput.disabled = true;
  autoSyncOneRingInput.disabled = true;
  injectPersonaInput.disabled = true;
  showCapsuleInput.disabled = true;
  autoInput.disabled = true;
  autoAllInput.disabled = true;
  try {
    await browser.storage.local.set({
      vcpWebConsent: {
        enabled: autoInput.checked,
        connector,
        autoAllTools: autoAllInput.checked,
      },
      vcpBridgeEnhance: {
        connector: connector || DEFAULT_CONNECTOR_NAME,
        memoryAgent,
        memoryMode,
        autoMention,
        autoSyncOneRing,
        injectPersonaOnStart,
        showCapsule,
      },
    });
    connectorInput.value = connector;
    memoryAgentInput.value = memoryAgent;
    setConsentBadge(autoInput.checked);
    setMessage(consentMessage, "网页联动与确认设置已保存并实时同步。", "success");
  } catch (error) {
    setMessage(consentMessage, `设置保存失败。${error.message}`, "error");
  } finally {
    saveButton.disabled = false;
    connectorInput.disabled = false;
    memoryAgentInput.disabled = false;
    memoryModeSelect.disabled = false;
    autoMentionInput.disabled = false;
    autoSyncOneRingInput.disabled = false;
    injectPersonaInput.disabled = false;
    showCapsuleInput.disabled = false;
    autoInput.disabled = false;
    autoAllInput.disabled = false;
  }
});

async function loadConsent() {
  connectorInput.disabled = true;
  memoryAgentInput.disabled = true;
  memoryModeSelect.disabled = true;
  autoMentionInput.disabled = true;
  autoSyncOneRingInput.disabled = true;
  injectPersonaInput.disabled = true;
  showCapsuleInput.disabled = true;
  autoInput.disabled = true;
  autoAllInput.disabled = true;
  try {
    const { vcpWebConsent, vcpBridgeEnhance } = await browser.storage.local.get([
      "vcpWebConsent",
      "vcpBridgeEnhance",
    ]);
    const savedConnector = typeof vcpWebConsent?.connector === "string" ? vcpWebConsent.connector.trim() : "";
    const enhanceConnector = typeof vcpBridgeEnhance?.connector === "string" ? vcpBridgeEnhance.connector.trim() : "";
    const connector = savedConnector || enhanceConnector || DEFAULT_CONNECTOR_NAME;
    const enabled = Boolean(connector && vcpWebConsent?.enabled === true);
    let mode = typeof vcpBridgeEnhance?.memoryMode === "string" ? vcpBridgeEnhance.memoryMode : "";
    if (!["every_turn", "first_turn", "manual"].includes(mode)) {
      mode = vcpBridgeEnhance?.autoRecallOnStart === false ? "manual" : "every_turn";
    }
    connectorInput.value = connector;
    memoryAgentInput.value = typeof vcpBridgeEnhance?.memoryAgent === "string" ? vcpBridgeEnhance.memoryAgent.trim() : "";
    memoryModeSelect.value = mode;
    autoMentionInput.checked = vcpBridgeEnhance?.autoMention !== false;
    autoSyncOneRingInput.checked = vcpBridgeEnhance?.autoSyncOneRing !== false;
    injectPersonaInput.checked = vcpBridgeEnhance?.injectPersonaOnStart !== false;
    showCapsuleInput.checked = vcpBridgeEnhance?.showCapsule !== false;
    autoInput.checked = enabled;
    autoAllInput.checked = vcpWebConsent?.autoAllTools === true;
    setConsentBadge(enabled);
    saveButton.disabled = false;
    connectorInput.disabled = false;
    memoryAgentInput.disabled = false;
    memoryModeSelect.disabled = false;
    autoMentionInput.disabled = false;
    autoSyncOneRingInput.disabled = false;
    injectPersonaInput.disabled = false;
    showCapsuleInput.disabled = false;
    autoInput.disabled = false;
    autoAllInput.disabled = false;
  } catch (error) {
    setMessage(consentMessage, `设置读取失败。${error.message}`, "error");
  }
}

loadConsent();
runAction("status", {}, true);

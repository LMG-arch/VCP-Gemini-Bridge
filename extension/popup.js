"use strict";

const browser = globalThis.browser ?? chrome;
const hostName = "com.vcp_gemini_tailscale.mcp";
const successMessages = {
  status: "状态已刷新。",
  start: "VCP MCP 服务已启动。",
  stop: "VCP MCP 服务已停止。",
  copy_url: "连接地址已复制。",
  funnel_on: "Funnel 已开启。",
  funnel_off: "Funnel 已关闭。",
};
const actions = Object.keys(successMessages);
const byId = (id) => document.getElementById(id);

const mountInput = byId("mount-path");
const connectorInput = byId("connector");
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
  consentBadge.textContent = enabled ? "已启用" : "已关闭";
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
  byId("running").textContent = state.running === true ? "运行中" : state.running === false ? "已停止" : "未知";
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
  for (const action of actions) byId(action).disabled = busy;
  byId("start").disabled ||= serviceState.running === true;
  byId("stop").disabled ||= serviceState.running === false;
  byId("copy_url").disabled ||= serviceState.running === false;
  byId("funnel_on").disabled ||= serviceState.running === false || serviceState.funnel === true;
  byId("funnel_off").disabled ||= serviceState.funnel === false;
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
  if (autoInput.checked && !connector) {
    setMessage(consentMessage, "启用前请输入连接的确切名称。", "error");
    connectorInput.focus();
    return;
  }
  saveButton.disabled = true;
  connectorInput.disabled = true;
  autoInput.disabled = true;
  autoAllInput.disabled = true;
  try {
    await browser.storage.local.set({
      vcpWebConsent: {
        enabled: autoInput.checked,
        connector,
        autoAllTools: autoAllInput.checked,
      },
    });
    connectorInput.value = connector;
    setConsentBadge(autoInput.checked);
    setMessage(consentMessage, autoInput.checked ? "网页自动确认已启用。" : "网页自动确认已关闭。", "success");
  } catch (error) {
    setMessage(consentMessage, `设置保存失败。${error.message}`, "error");
  } finally {
    saveButton.disabled = false;
    connectorInput.disabled = false;
    autoInput.disabled = false;
    autoAllInput.disabled = false;
  }
});

async function loadConsent() {
  connectorInput.disabled = true;
  autoInput.disabled = true;
  autoAllInput.disabled = true;
  try {
    const { vcpWebConsent } = await browser.storage.local.get("vcpWebConsent");
    const connector = typeof vcpWebConsent?.connector === "string" ? vcpWebConsent.connector.trim() : "";
    const enabled = Boolean(connector && vcpWebConsent?.enabled === true);
    connectorInput.value = connector;
    autoInput.checked = enabled;
    autoAllInput.checked = vcpWebConsent?.autoAllTools === true;
    setConsentBadge(enabled);
    saveButton.disabled = false;
    connectorInput.disabled = false;
    autoInput.disabled = false;
    autoAllInput.disabled = false;
  } catch (error) {
    setMessage(consentMessage, `设置读取失败。${error.message}`, "error");
  }
}

loadConsent();
runAction("status", {}, true);

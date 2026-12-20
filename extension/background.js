"use strict";

const browser = globalThis.browser ?? chrome;
const HOST_NAME = "com.vcp_gemini_tailscale.mcp";
const STATUS_CACHE_TTL_MS = 5000;

let cachedStatus = null;
let cachedAt = 0;
let inflightStatus = null;

async function callNative(action, options = {}) {
  return browser.runtime.sendNativeMessage(HOST_NAME, { action, ...options });
}

async function getBridgeStatus(force = false, mountPath = "/vcp") {
  const now = Date.now();
  if (!force && cachedStatus && now - cachedAt < STATUS_CACHE_TTL_MS) {
    return cachedStatus;
  }
  if (!force && inflightStatus) {
    return inflightStatus;
  }
  inflightStatus = callNative("status", { mount_path: mountPath || "/vcp" })
    .then((reply) => {
      cachedStatus = reply;
      cachedAt = Date.now();
      return reply;
    })
    .catch((err) => ({
      ok: false,
      running: false,
      funnel: false,
      message: err?.message || "无法连接本机宿主",
    }))
    .finally(() => {
      inflightStatus = null;
    });
  return inflightStatus;
}

browser.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  if (message.type === "vcp:get_status") {
    getBridgeStatus(Boolean(message.force), message.mountPath || "/vcp").then(sendResponse);
    return true;
  }

  if (message.type === "vcp:ensure_online") {
    callNative("ensure_online", { mount_path: message.mountPath || "/vcp" })
      .then((reply) => {
        cachedStatus = reply;
        cachedAt = Date.now();
        sendResponse(reply);
      })
      .catch((err) => {
        sendResponse({
          ok: false,
          running: false,
          funnel: false,
          message: err?.message || "一键接通失败",
        });
      });
    return true;
  }

  if (message.type === "vcp:recall_memory") {
    callNative("recall_memory", {
      query: String(message.query || "").slice(0, 1000),
      agent_name: String(message.agentName || "").slice(0, 120),
      include_onering: message.includeOneRing !== false,
      include_persona: message.includePersona === true,
      conversation: Array.isArray(message.conversation) ? message.conversation.slice(-8) : [],
      max_chars: Number(message.maxChars || 3200),
    })
      .then(sendResponse)
      .catch((err) => {
        sendResponse({
          ok: false,
          message: err?.message || "VCP 记忆召回失败",
        });
      });
    return true;
  }

  if (message.type === "vcp:record_onering") {
    callNative("record_onering", {
      agent_name: String(message.agentName || "").slice(0, 120),
      user_text: String(message.userText || "").slice(0, 2000),
      assistant_text: String(message.assistantText || "").slice(0, 2400),
      frontend_source: "GeminiWeb",
    })
      .then(sendResponse)
      .catch((err) => {
        sendResponse({
          ok: false,
          message: err?.message || "OneRing 同步失败",
        });
      });
    return true;
  }

  if (message.type === "vcp:list_devices") {
    callNative("list_devices", {
      online_only: message.onlineOnly === true,
    })
      .then(sendResponse)
      .catch((err) => {
        sendResponse({
          ok: false,
          devices: [],
          message: err?.message || "获取设备列表失败",
        });
      });
    return true;
  }

  return false;
});

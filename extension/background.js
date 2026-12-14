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

  return false;
});

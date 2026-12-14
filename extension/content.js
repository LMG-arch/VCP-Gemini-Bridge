(() => {
  "use strict";

  const browser = globalThis.browser ?? chrome;
  const DEFAULT_CONNECTOR_NAME = "VCP Gemini Bridge";
  const cardSelector = "remy-confirmation-card-v2, remy-confirmation-card";
  const headingSelector = "h1, h2, h3, h4";
  const excludedContext = [
    "[data-preview-consent-card]", "[data-gb-hijacked]", "gem-banner", ".gem-banner-container",
    "user-query", "user-query-content", "message-content", ".markdown", "[contenteditable]",
    '[data-message-author-role="user"]',
  ].join(", ");
  const unsupportedDetails = 'pre, code, input, textarea, select, iframe, a, [role="link"], [contenteditable]';
  const denyLabels = new Set(["不允许", "拒绝", "取消", "don't allow", "don’t allow", "deny", "cancel", "reject"]);
  const onceLabels = new Set(["允许一次", "允许此次操作", "allow once", "allow this action"]);
  const persistentLabels = new Set(["始终允许", "always allow"]);

  const safeTools = [
    "vcp_get_status", "vcp_list_agents", "vcp_activate_agent", "vcp_memory_search",
    "vcp_diary_search", "vcp_onering_read", "vcp_list_tools", "vcp_get_tool_detail", "vcp_tool_call_records",
  ];
  const mutatingTools = [
    "vcp_diary_write", "vcp_onering_sync", "vcp_projectforge", "vcp_call_tool",
  ];

  function buildPromptSet(tools) {
    return new Set(tools.flatMap((tool) =>
      [tool, tool.replace(/_/g, " ")].flatMap((title) => [
        `要允许 Gemini 使用“${title}”吗？`,
        `Allow Gemini to use “${title}”?`,
        `Allow Gemini to use "${title}"?`,
      ])
    ));
  }

  const safePrompts = buildPromptSet(safeTools);
  const allPrompts = buildPromptSet([...safeTools, ...mutatingTools]);
  const consentExplanation = "选择允许 Gemini 在此应用上执行操作，无需再询问。";
  const clickedCards = new WeakSet();
  const rerenderCooldownMs = 500;

  let lastApproval;
  let detector;
  let connector = "";
  let autoAllTools = false;
  let enhanceConnector = DEFAULT_CONNECTOR_NAME;
  let autoMention = true;
  let showCapsule = true;
  let revision = 0;
  let timer;
  let isHandlingSubmit = false;
  let bypassNextSubmit = false;
  let capsuleHost = null;
  let capsuleRefs = null;
  let capsuleCollapsed = false;
  let statusRefreshTimer = null;

  function parseConfig(value) {
    if (value?.enabled !== true || typeof value.connector !== "string") {
      return { connector: "", autoAllTools: false };
    }
    return { connector: value.connector.trim(), autoAllTools: value.autoAllTools === true };
  }

  function parseEnhance(consentVal, enhanceVal) {
    const c1 = typeof enhanceVal?.connector === "string" ? enhanceVal.connector.trim() : "";
    const c2 = typeof consentVal?.connector === "string" ? consentVal.connector.trim() : "";
    return {
      connector: c1 || c2 || DEFAULT_CONNECTOR_NAME,
      autoMention: enhanceVal?.autoMention !== false,
      showCapsule: enhanceVal?.showCapsule !== false,
    };
  }

  function visible(node) {
    if (!node?.isConnected || !node.getClientRects().length) return false;
    for (let element = node; element; element = element.parentElement) {
      if (element.hidden || element.inert || element.getAttribute("aria-hidden") === "true") return false;
      const style = getComputedStyle(element);
      if (style.display === "none" || style.visibility !== "visible" || Number(style.opacity) === 0) return false;
    }
    return true;
  }

  function actionable(node) {
    return node instanceof HTMLButtonElement && !node.matches(":disabled") &&
      !node.closest('[aria-disabled="true"]') && (!node.form || node.type === "button") && visible(node) &&
      getComputedStyle(node).pointerEvents !== "none";
  }

  function findApproval(name, allowAll) {
    if (!detector || document.hidden || !name) return null;
    const cards = [...document.querySelectorAll(cardSelector)].filter((card) =>
      [...card.querySelectorAll("button")].some((button) =>
        onceLabels.has(button.textContent.trim().toLowerCase()) && actionable(button)
      )
    );
    if (cards.length !== 1) return null;
    const card = cards[0];
    if (clickedCards.has(card) || !visible(card) || card.closest(excludedContext) ||
        card.querySelector(`${excludedContext}, ${unsupportedDetails}`)) return null;

    const [match, another] = detector.scanGeminiConsentCards(card.parentElement);
    if (!match || another || match.hideEl !== card || match.isGemBanner || match.source !== name) return null;
    if (!allowAll && (match.risky || match.commandText)) return null;

    const headings = card.querySelectorAll(headingSelector);
    if (headings.length !== 1 || !visible(headings[0]) || headings[0].textContent.trim() !== name ||
        headings[0].innerText.trim() !== name) return null;

    const promptPool = allowAll ? allPrompts : safePrompts;
    const counts = { deny: 0, once: 0, persistent: 0, prompt: 0 };
    const controlSelector = 'button, [role="button"]';
    const controls = card.querySelectorAll(controlSelector);
    let buttonPrompt = "";
    for (const button of controls) {
      if (!actionable(button) || button.closest(headingSelector)) return null;
      const text = button.innerText.trim();
      const ariaLabel = button.getAttribute("aria-label");
      if (text !== button.textContent.trim() || (ariaLabel !== null && ariaLabel.trim() !== text) ||
          button.hasAttribute("aria-labelledby")) return null;
      const label = text.toLowerCase();
      if (denyLabels.has(label) && button === match.buttons.denyEl) counts.deny++;
      else if (onceLabels.has(label) && button === match.buttons.onceEl) counts.once++;
      else if (persistentLabels.has(label) && button === match.buttons.persistentEl) counts.persistent++;
      else if (promptPool.has(text) && button === match.detailToggleEl) {
        buttonPrompt = text;
        counts.prompt++;
      } else return null;
    }

    const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
    let otherText = "";
    for (let text = walker.nextNode(); text; text = walker.nextNode()) {
      if (!text.parentElement.closest(`${headingSelector}, ${controlSelector}`)) otherText += text.data;
    }
    const body = otherText.replace(/\s+/g, " ").trim();
    const promptBody = body === consentExplanation ? "" : body;
    const prompt = buttonPrompt || promptBody;
    if (counts.deny !== 1 || counts.once !== 1 || counts.persistent > 1 || counts.prompt > 1 ||
        (buttonPrompt && promptBody) || !promptPool.has(prompt)) return null;

    const key = JSON.stringify([location.pathname, name, prompt]);
    if (lastApproval?.key === key && performance.now() - lastApproval.time < rerenderCooldownMs) return null;
    return { card, key, button: match.buttons.onceEl };
  }

  async function approve() {
    if (!connector || !document.querySelector(cardSelector)) return;
    const version = revision;
    const candidate = findApproval(connector, autoAllTools);
    if (!candidate) return;
    try {
      const { vcpWebConsent } = await browser.storage.local.get("vcpWebConsent");
      const parsed = parseConfig(vcpWebConsent);
      if (version !== revision || parsed.connector !== connector || parsed.autoAllTools !== autoAllTools) return;
      const current = findApproval(connector, autoAllTools);
      if (current?.card !== candidate.card || current.button !== candidate.button || current.key !== candidate.key) return;
      clickedCards.add(current.card);
      lastApproval = { key: current.key, time: performance.now() };
      current.button.click();
    } catch {
      // 忽略异常，保留由用户手动确认
    }
  }

  function schedule() {
    if (timer !== undefined || !connector || !document.querySelector(cardSelector)) return;
    timer = setTimeout(() => {
      timer = undefined;
      void approve();
    }, 100);
  }

  const observer = new MutationObserver((mutations) => {
    if (!connector) return;
    for (const m of mutations) {
      if (m.addedNodes.length > 0 && document.querySelector(cardSelector)) {
        schedule();
        return;
      }
    }
  });

  // --- 输入区感知、自动挂载 @连接器 与极简状态胶囊 ---
  function findEditor() {
    const selectors = [
      '.ql-editor[contenteditable="true"]',
      'rich-textarea [contenteditable="true"]',
      '[role="textbox"][contenteditable="true"]',
      'textarea[aria-label]',
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (visible(el)) return el;
      }
    }
    return null;
  }

  function getEditorText(editor) {
    if (!editor) return "";
    if (editor instanceof HTMLTextAreaElement || editor instanceof HTMLInputElement) {
      return editor.value || "";
    }
    return (editor.innerText || editor.textContent || "").replace(/\u200B/g, "");
  }

  function findSendButton() {
    const selectors = [
      'button[aria-label*="发送"]',
      'button[aria-label*="Send"]',
      'button.send-button',
      'button[mattooltip*="发送"]',
      'button[mattooltip*="Send"]',
    ];
    for (const sel of selectors) {
      for (const btn of document.querySelectorAll(sel)) {
        if (visible(btn) && !btn.disabled && btn.getAttribute("aria-disabled") !== "true") {
          return btn;
        }
      }
    }
    return null;
  }

  function isFreshConversation() {
    return document.querySelectorAll(
      'user-query, user-query-content, [data-message-author-role="user"]'
    ).length === 0;
  }

  function placeCaretAtStart(editor) {
    editor.focus();
    if (editor instanceof HTMLTextAreaElement || editor instanceof HTMLInputElement) {
      editor.setSelectionRange(0, 0);
      return;
    }
    const sel = window.getSelection();
    if (!sel) return;
    const range = document.createRange();
    range.selectNodeContents(editor);
    range.collapse(true);
    sel.removeAllRanges();
    sel.addRange(range);
  }

  function insertTextAtCaret(editor, text) {
    if (editor instanceof HTMLTextAreaElement || editor instanceof HTMLInputElement) {
      const start = editor.selectionStart ?? 0;
      const end = editor.selectionEnd ?? start;
      editor.setRangeText(text, start, end, "end");
      editor.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }
    const ok = typeof document.execCommand === "function" && document.execCommand("insertText", false, text);
    if (!ok) {
      editor.textContent = text + getEditorText(editor);
      editor.dispatchEvent(new InputEvent("input", { bubbles: true, data: text, inputType: "insertText" }));
    }
  }

  async function trySelectMentionOption(targetName, maxWaitMs = 420) {
    const targetLower = targetName.toLowerCase();
    const optionSelector = '[role="listbox"] [role="option"], mat-option, .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button';
    const deadline = performance.now() + maxWaitMs;
    while (performance.now() < deadline) {
      const candidates = [...document.querySelectorAll(optionSelector)];
      for (const opt of candidates) {
        if (!visible(opt)) continue;
        const txt = (opt.innerText || opt.textContent || "").trim().toLowerCase();
        if (txt && txt.includes(targetLower)) {
          opt.click();
          return true;
        }
      }
      await new Promise((r) => setTimeout(r, 60));
    }
    return false;
  }

  async function injectConnectorMention(editor, targetName, { atStart = true } = {}) {
    if (!editor || !targetName) return "none";
    const existing = getEditorText(editor);
    if (existing.toLowerCase().includes(`@${targetName.toLowerCase()}`)) {
      return "already";
    }
    if (atStart) {
      placeCaretAtStart(editor);
    } else {
      editor.focus();
    }
    const prefix = `@${targetName}`;
    insertTextAtCaret(editor, prefix);
    const selected = await trySelectMentionOption(targetName);
    if (selected) return "chip";
    // 若未弹出联想框，补一个空格隔离后续正文
    insertTextAtCaret(editor, " ");
    return "text";
  }

  function setCapsuleHint(text) {
    if (!capsuleRefs?.hint) return;
    capsuleRefs.hint.textContent = text;
    capsuleRefs.hint.hidden = !text;
    if (text) {
      clearTimeout(capsuleRefs.hintTimer);
      capsuleRefs.hintTimer = setTimeout(() => {
        if (capsuleRefs?.hint) capsuleRefs.hint.hidden = true;
      }, 2600);
    }
  }

  async function triggerManualMount() {
    const editor = findEditor();
    if (!editor) {
      setCapsuleHint("未找到 Gemini 输入框");
      return;
    }
    const mode = await injectConnectorMention(editor, enhanceConnector, { atStart: true });
    if (mode === "already") {
      setCapsuleHint("已含 @" + enhanceConnector);
    } else if (mode === "chip") {
      setCapsuleHint("已挂载 @" + enhanceConnector);
    } else {
      setCapsuleHint("已插入 @" + enhanceConnector);
    }
  }

  function renderBridgeStatus(reply) {
    if (!capsuleRefs) return;
    const { dot, statusBtn, wakeBtn } = capsuleRefs;
    const running = reply?.running === true;
    const funnel = reply?.funnel === true;
    const scale = typeof reply?.vcp?.callablePluginCount === "number"
      ? `${reply.vcp.callablePluginCount} 工具`
      : "";
    if (running && funnel) {
      dot.dataset.state = "ok";
      statusBtn.title = `VCP 已在线${scale ? " · " + scale : ""}（点击刷新）`;
      wakeBtn.hidden = true;
    } else if (running) {
      dot.dataset.state = "warn";
      statusBtn.title = "本地服务已运行，Funnel 未开启（点击刷新）";
      wakeBtn.hidden = false;
    } else {
      dot.dataset.state = "down";
      statusBtn.title = reply?.message || "VCP 服务未连接（点击刷新）";
      wakeBtn.hidden = false;
    }
  }

  async function refreshBridgeStatus(force = false) {
    if (!showCapsule || !capsuleRefs) return;
    try {
      const reply = await browser.runtime.sendMessage({ type: "vcp:get_status", force });
      renderBridgeStatus(reply);
    } catch {
      renderBridgeStatus({ running: false, funnel: false });
    }
  }

  async function ensureBridgeOnlineFromWeb() {
    if (!capsuleRefs) return;
    const { wakeBtn } = capsuleRefs;
    wakeBtn.disabled = true;
    wakeBtn.textContent = "连接中…";
    try {
      const reply = await browser.runtime.sendMessage({ type: "vcp:ensure_online" });
      renderBridgeStatus(reply);
      setCapsuleHint(reply?.ok ? (reply.message || "已接通 VCP") : (reply?.message || "接通失败"));
    } catch {
      setCapsuleHint("无法访问本机宿主");
    } finally {
      wakeBtn.disabled = false;
      wakeBtn.textContent = "⚡ 接通";
    }
  }

  function ensureCapsuleMounted() {
    if (!showCapsule) {
      if (capsuleHost) {
        capsuleHost.remove();
        capsuleHost = null;
        capsuleRefs = null;
      }
      return;
    }
    if (capsuleHost?.isConnected) return;
    const host = document.createElement("div");
    host.id = "vcp-gemini-capsule-host";
    const shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        :host {
          position: fixed;
          right: 18px;
          bottom: 18px;
          z-index: 2147483000;
          font-family: "Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", system-ui, sans-serif;
        }
        .wrap { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
        .hint {
          padding: 4px 10px; border-radius: 999px; font-size: 11.5px;
          background: rgba(15, 23, 42, 0.9); color: #f8fafc;
          border: 1px solid rgba(148, 163, 184, 0.28);
          box-shadow: 0 4px 14px rgba(0, 0, 0, 0.22);
        }
        .bar {
          display: flex; align-items: center; gap: 6px; padding: 5px 8px;
          border-radius: 999px;
          background: rgba(23, 28, 37, 0.86);
          backdrop-filter: blur(10px);
          color: #f1f5f9;
          border: 1px solid rgba(148, 163, 184, 0.25);
          box-shadow: 0 6px 20px rgba(0, 0, 0, 0.25);
        }
        .status-btn {
          display: inline-flex; align-items: center; gap: 6px;
          border: 0; background: transparent; color: inherit; cursor: pointer;
          padding: 2px 4px; font-size: 12px; font-weight: 600;
        }
        .dot { width: 8px; height: 8px; border-radius: 50%; background: #94a3b8; }
        .dot[data-state="ok"] { background: #22c55e; box-shadow: 0 0 8px rgba(34, 197, 94, 0.6); }
        .dot[data-state="warn"] { background: #f59e0b; }
        .dot[data-state="down"] { background: #ef4444; }
        .act {
          border: 1px solid rgba(124, 93, 250, 0.45);
          background: rgba(124, 93, 250, 0.24);
          color: #e9e4ff;
          border-radius: 999px;
          padding: 3px 9px;
          font-size: 11.5px;
          font-weight: 600;
          cursor: pointer;
        }
        .act:hover { background: rgba(124, 93, 250, 0.42); }
        .wake {
          border-color: rgba(245, 158, 11, 0.55);
          background: rgba(245, 158, 11, 0.22);
          color: #fef3c7;
        }
        .fold {
          border: 0; background: transparent; color: #94a3b8; cursor: pointer;
          font-size: 12px; padding: 2px 4px; line-height: 1;
        }
        .bar.is-collapsed .act, .bar.is-collapsed .wake, .bar.is-collapsed .lbl { display: none; }
      </style>
      <div class="wrap">
        <div class="hint" id="vcp-hint" hidden></div>
        <div class="bar" id="vcp-bar">
          <button type="button" class="status-btn" id="vcp-status-btn" title="刷新 VCP 状态">
            <span class="dot" id="vcp-dot"></span>
            <span class="lbl">VCP</span>
          </button>
          <button type="button" class="act" id="vcp-mount-btn" title="向输入框插入 @连接器 (Alt+V)">@挂载</button>
          <button type="button" class="act wake" id="vcp-wake-btn" hidden title="一键启动本机服务并开启 Funnel">⚡ 接通</button>
          <button type="button" class="fold" id="vcp-fold-btn" title="收起/展开">▾</button>
        </div>
      </div>
    `;
    (document.body || document.documentElement).appendChild(host);
    capsuleHost = host;
    const bar = shadow.getElementById("vcp-bar");
    const foldBtn = shadow.getElementById("vcp-fold-btn");
    const statusBtn = shadow.getElementById("vcp-status-btn");
    const mountBtn = shadow.getElementById("vcp-mount-btn");
    const wakeBtn = shadow.getElementById("vcp-wake-btn");
    capsuleRefs = {
      bar,
      dot: shadow.getElementById("vcp-dot"),
      hint: shadow.getElementById("vcp-hint"),
      statusBtn,
      mountBtn,
      wakeBtn,
      hintTimer: null,
    };

    statusBtn.addEventListener("click", () => void refreshBridgeStatus(true));
    mountBtn.addEventListener("click", () => void triggerManualMount());
    wakeBtn.addEventListener("click", () => void ensureBridgeOnlineFromWeb());
    foldBtn.addEventListener("click", () => {
      capsuleCollapsed = !capsuleCollapsed;
      bar.classList.toggle("is-collapsed", capsuleCollapsed);
      foldBtn.textContent = capsuleCollapsed ? "▸" : "▾";
    });
    void refreshBridgeStatus(false);
  }

  async function handleAutoMentionBeforeSubmit(editor) {
    if (isHandlingSubmit || !autoMention || !enhanceConnector) return;
    isHandlingSubmit = true;
    try {
      await injectConnectorMention(editor, enhanceConnector, { atStart: true });
      await new Promise((r) => setTimeout(r, 90));
      bypassNextSubmit = true;
      const sendBtn = findSendButton();
      if (sendBtn) {
        sendBtn.click();
      } else {
        editor.dispatchEvent(new KeyboardEvent("keydown", {
          key: "Enter", code: "Enter", bubbles: true, cancelable: true,
        }));
      }
    } finally {
      setTimeout(() => {
        bypassNextSubmit = false;
        isHandlingSubmit = false;
      }, 150);
    }
  }

  function shouldAutoMentionSubmit(editor) {
    if (!autoMention || !enhanceConnector || bypassNextSubmit || isHandlingSubmit) return false;
    if (!editor || !isFreshConversation()) return false;
    const text = getEditorText(editor).trim();
    if (!text || text.includes("@")) return false;
    return true;
  }

  document.addEventListener("keydown", (event) => {
    if (event.altKey && !event.ctrlKey && !event.metaKey && event.key.toLowerCase() === "v") {
      event.preventDefault();
      void triggerManualMount();
      return;
    }
    if (event.key !== "Enter" || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey || event.isComposing) {
      return;
    }
    const editor = findEditor();
    if (!editor || (!editor.contains(event.target) && document.activeElement !== editor)) return;
    if (shouldAutoMentionSubmit(editor)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      void handleAutoMentionBeforeSubmit(editor);
    }
  }, true);

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const sendBtn = target.closest('button[aria-label*="发送"], button[aria-label*="Send"], button.send-button');
    if (!sendBtn || sendBtn.disabled) return;
    const editor = findEditor();
    if (shouldAutoMentionSubmit(editor)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      void handleAutoMentionBeforeSubmit(editor);
    }
  }, true);

  function configure(consentVal, enhanceVal) {
    revision++;
    const parsed = parseConfig(consentVal);
    connector = parsed.connector;
    autoAllTools = parsed.autoAllTools;
    const enh = parseEnhance(consentVal, enhanceVal);
    enhanceConnector = enh.connector;
    autoMention = enh.autoMention;
    showCapsule = enh.showCapsule;

    observer.disconnect();
    clearTimeout(timer);
    timer = undefined;
    if (connector) {
      observer.observe(document.documentElement, { childList: true, subtree: true });
      schedule();
    }
    ensureCapsuleMounted();
  }

  browser.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (changes.vcpWebConsent || changes.vcpBridgeEnhance) {
      browser.storage.local.get(["vcpWebConsent", "vcpBridgeEnhance"]).then(({ vcpWebConsent, vcpBridgeEnhance }) => {
        configure(vcpWebConsent, vcpBridgeEnhance);
      }).catch(() => {});
    }
  });

  document.addEventListener("visibilitychange", () => {
    schedule();
    if (!document.hidden && showCapsule) {
      void refreshBridgeStatus(false);
    }
  });

  browser.storage.local.get(["vcpWebConsent", "vcpBridgeEnhance"]).then(({ vcpWebConsent, vcpBridgeEnhance }) => {
    if (revision === 0) configure(vcpWebConsent, vcpBridgeEnhance);
  }).catch(() => {});

  statusRefreshTimer = setInterval(() => {
    if (!document.hidden && showCapsule) {
      void refreshBridgeStatus(false);
    }
  }, 30000);
  void statusRefreshTimer;

  import(browser.runtime.getURL("consent_detector.js")).then((module) => {
    detector = module;
    schedule();
  }).catch(() => {});
})();

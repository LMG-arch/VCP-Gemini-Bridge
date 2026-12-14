(() => {
  "use strict";

  const browser = globalThis.browser ?? chrome;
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
  let revision = 0;
  let timer;

  function parseConfig(value) {
    if (value?.enabled !== true || typeof value.connector !== "string") {
      return { connector: "", autoAllTools: false };
    }
    return { connector: value.connector.trim(), autoAllTools: value.autoAllTools === true };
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
    if (timer !== undefined || !connector) return;
    timer = setTimeout(() => {
      timer = undefined;
      void approve();
    }, 120);
  }

  const observer = new MutationObserver(schedule);
  function configure(value) {
    revision++;
    const parsed = parseConfig(value);
    connector = parsed.connector;
    autoAllTools = parsed.autoAllTools;
    observer.disconnect();
    clearTimeout(timer);
    timer = undefined;
    if (!connector) return;
    observer.observe(document.documentElement, {
      childList: true, subtree: true, characterData: true, attributes: true,
    });
    schedule();
  }

  browser.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && changes.vcpWebConsent) configure(changes.vcpWebConsent.newValue);
  });
  document.addEventListener("visibilitychange", schedule);
  browser.storage.local.get("vcpWebConsent").then(({ vcpWebConsent }) => {
    if (revision === 0) configure(vcpWebConsent);
  }).catch(() => {});
  import(browser.runtime.getURL("consent_detector.js")).then((module) => {
    detector = module;
    schedule();
  }).catch(() => {});
})();

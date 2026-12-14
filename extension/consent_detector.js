// Gemini 网页层工具确认卡片识别模块（引自 Gemini Bridge 卡片识别机制并适配 VCP）

export function describeGeminiConsent(labels) {
  const names = new Set(
    labels.map((label) =>
      String(label ?? "")
        .trim()
        .toLowerCase()
        .replace(/[’']/g, "")
        .replace(/\s+/g, "")
    )
  );
  const has = (...words) => words.some((word) => names.has(word));
  if (!has("不允许", "拒绝", "取消", "dontallow", "deny", "cancel", "reject")) return null;

  const choices = {
    once: has("允许一次", "允许此次操作", "allowonce", "allowthisaction"),
    unspecified: has("允许", "allow", "approve"),
    persistent: has("始终允许", "alwaysallow"),
  };
  return Object.values(choices).some(Boolean) ? choices : null;
}

const DENY_WORDS = new Set(["不允许", "拒绝", "取消", "dontallow", "deny", "cancel", "reject"]);
const ONCE_WORDS = new Set(["允许一次", "允许此次操作", "allowonce", "allowthisaction"]);
const UNSPEC_WORDS = new Set(["允许", "allow", "approve"]);
const PERSIST_WORDS = new Set(["始终允许", "alwaysallow"]);

const RISKY_TEXT_RE =
  /(rm\s+-rf|sudo\b|shutdown|poweroff|reboot|systemctl\s+(poweroff|suspend)|git[\s_-]+(push|exec)|delete[\s_-]+file|sk-[a-z0-9]{16,}|ghp_[a-z0-9]{20,}|api[_-]?key|secret|password|token)/i;

const BOILERPLATE_RE =
  /选择允许\s*Gemini\s*在此应用上执行操作[，,]?\s*无需再询问[。.]?|查看权限|Allow\s+Gemini\s+to\s+take\s+action[^.]*\.?|View\s+permissions/gi;

const OUTER_GUARD_WORDS = new Set([
  "答得好", "答得不好", "复制", "复制提示", "显示更多选项", "更多选项", "思考完毕", "修改",
  "goodresponse", "badresponse", "copy", "copyprompt", "moreoptions", "showmoreoptions", "showthinking", "edit",
]);

const FORBIDDEN_HIDE_TAGS = new Set([
  "BODY", "HTML", "MAIN", "SECTION", "ARTICLE", "MODEL-RESPONSE", "MESSAGE-CONTENT", "CONVERSATION-CONTAINER", "CHAT-WINDOW",
]);

const DIRECT_CARD_SELECTOR =
  "remy-confirmation-card-v2, remy-confirmation-card, section.gem-banner-container, .gem-banner-container, gem-banner, [data-preview-consent-card]";
const GEM_BANNER_TITLE_SELECTOR = '[data-test-id="gem-banner-title-slot"]';
const GEM_BANNER_DESC_SELECTOR = '[data-test-id="gem-banner-description-slot"]';
const DETAIL_TOGGLE_WORDS_RE =
  /^(展开文字|收起文字|展开|收起|expand|collapse|show\s+more|show\s+less|expand\s+text|collapse\s+text)$/i;

function normalizeLabel(text) {
  return String(text ?? "").trim().toLowerCase().replace(/[’']/g, "").replace(/\s+/g, "");
}

function isVisibleButton(node) {
  if (!node || !(node instanceof HTMLElement)) return false;
  if (node.disabled || node.getAttribute("aria-disabled") === "true" || node.hidden) return false;
  const style = getComputedStyle(node);
  if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}

function buttonText(node) {
  return (node.innerText || node.textContent || node.getAttribute("aria-label") || "").trim();
}

function fastButtonText(node) {
  const txt = node.textContent;
  if (typeof txt === "string") {
    const trimmed = txt.trim();
    if (trimmed) return trimmed;
    const aria = node.getAttribute?.("aria-label");
    return typeof aria === "string" ? aria.trim() : "";
  }
  return (node.innerText || node.getAttribute?.("aria-label") || "").trim();
}

function hasOuterGuardButton(buttons) {
  return buttons.some((b) => OUTER_GUARD_WORDS.has(normalizeLabel(buttonText(b))));
}

function findSafeHideContainer(cardEl, root, ignoreRoot) {
  const direct = cardEl.closest(DIRECT_CARD_SELECTOR);
  if (direct && (!ignoreRoot || !ignoreRoot.contains(direct))) {
    const directBtns = [...direct.querySelectorAll('button, [role="button"]')].filter(
      (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
    );
    if (directBtns.length >= 2 && directBtns.length <= 8 && !hasOuterGuardButton(directBtns)) {
      return direct;
    }
  }

  const descSlot = cardEl.closest(GEM_BANNER_DESC_SELECTOR);
  const bannerHost = descSlot?.parentElement;
  if (
    bannerHost && bannerHost !== root && bannerHost !== document.body && bannerHost !== document.documentElement &&
    !FORBIDDEN_HIDE_TAGS.has(bannerHost.tagName) && (!ignoreRoot || !ignoreRoot.contains(bannerHost)) &&
    bannerHost.querySelector(GEM_BANNER_TITLE_SELECTOR)
  ) {
    const bannerBtns = [...bannerHost.querySelectorAll('button, [role="button"]')].filter(
      (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
    );
    if (bannerBtns.length >= 2 && bannerBtns.length <= 8 && !hasOuterGuardButton(bannerBtns)) {
      return bannerHost;
    }
  }

  let hideEl = cardEl;
  let cur = cardEl.parentElement;
  for (let i = 0; i < 3 && cur && cur !== root && cur !== document.body && cur !== document.documentElement; i++) {
    if (FORBIDDEN_HIDE_TAGS.has(cur.tagName)) break;
    if (ignoreRoot && (cur === ignoreRoot || ignoreRoot.contains(cur))) break;
    const btns = [...cur.querySelectorAll('button, [role="button"]')].filter(
      (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
    );
    if (btns.length > 6 || hasOuterGuardButton(btns)) break;
    const curText = (cur.innerText || cur.textContent || "").replace(/\s+/g, " ").trim();
    if (curText.length > 420 || /正在等待你输入|waiting for your input/i.test(curText)) break;
    const prevText = (hideEl.innerText || hideEl.textContent || "").replace(/\s+/g, " ").trim();
    if (curText.length - prevText.length <= 64) {
      hideEl = cur;
      if (cur.querySelector("h1, h2, h3, h4")) break;
    } else {
      break;
    }
    cur = cur.parentElement;
  }
  return hideEl;
}

function nonButtonTextLength(container, buttons) {
  let full = (container.innerText || container.textContent || "").replace(/\s+/g, " ").trim();
  for (const b of buttons) {
    const label = buttonText(b);
    if (label) full = full.replace(label, " ");
  }
  return full.replace(/\s+/g, "").length;
}

function findCardContainer(btn, root, ignoreRoot) {
  let cur = btn.parentElement;
  let depth = 0;
  let best = null;
  while (cur && cur !== root && cur !== document.body && cur !== document.documentElement && depth < 7) {
    if (ignoreRoot && (cur === ignoreRoot || ignoreRoot.contains(cur))) return best;
    const btns = [...cur.querySelectorAll('button, [role="button"]')].filter(
      (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
    );
    if (btns.length >= 2 && btns.length <= 8) {
      const labels = btns.map(buttonText).filter(Boolean);
      const choices = describeGeminiConsent(labels);
      if (choices) {
        best = { cardEl: cur, buttons: btns, labels, choices };
        if (nonButtonTextLength(cur, btns) >= 8) return best;
        let outer = cur.parentElement;
        let climb = 0;
        while (outer && outer !== root && outer !== document.body && outer !== document.documentElement && outer.tagName !== "MAIN" && climb < 2) {
          if (ignoreRoot && (outer === ignoreRoot || ignoreRoot.contains(outer))) break;
          const outerBtns = [...outer.querySelectorAll('button, [role="button"]')].filter(
            (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
          );
          if (outerBtns.length > 8) break;
          if (nonButtonTextLength(outer, outerBtns) >= 8) {
            const outerLabels = outerBtns.map(buttonText).filter(Boolean);
            const outerChoices = describeGeminiConsent(outerLabels);
            if (outerChoices) return { cardEl: outer, buttons: outerBtns, labels: outerLabels, choices: outerChoices };
          }
          outer = outer.parentElement;
          climb += 1;
        }
        return best;
      }
    }
    cur = cur.parentElement;
    depth += 1;
  }
  return best;
}

export function scanGeminiConsentCards(root = document, ignoreRoot = null) {
  const rawButtons = root.querySelectorAll('button, [role="button"]');
  const seenHideEls = new Set();
  const detected = [];

  for (const btn of rawButtons) {
    if (ignoreRoot && ignoreRoot.contains(btn)) continue;
    const norm = normalizeLabel(fastButtonText(btn));
    if (!DENY_WORDS.has(norm) || !isVisibleButton(btn)) continue;
    const match = findCardContainer(btn, root, ignoreRoot);
    if (!match) continue;

    const hideEl = findSafeHideContainer(match.cardEl, root, ignoreRoot);
    let duplicate = false;
    for (const prev of seenHideEls) {
      if (prev === hideEl || prev.contains(hideEl) || hideEl.contains(prev)) {
        duplicate = true;
        break;
      }
    }
    if (duplicate) continue;
    seenHideEls.add(hideEl);

    const hideButtons = [...hideEl.querySelectorAll('button, [role="button"]')].filter(
      (b) => (!ignoreRoot || !ignoreRoot.contains(b)) && isVisibleButton(b)
    );
    const effectiveButtons = hideButtons.length >= match.buttons.length ? hideButtons : match.buttons;

    const mapped = { onceEl: null, unspecifiedEl: null, persistentEl: null, denyEl: null };
    for (const b of effectiveButtons) {
      const k = normalizeLabel(buttonText(b));
      if (DENY_WORDS.has(k) && !mapped.denyEl) mapped.denyEl = b;
      else if (ONCE_WORDS.has(k) && !mapped.onceEl) mapped.onceEl = b;
      else if (UNSPEC_WORDS.has(k) && !mapped.unspecifiedEl) mapped.unspecifiedEl = b;
      else if (PERSIST_WORDS.has(k) && !mapped.persistentEl) mapped.persistentEl = b;
    }

    const rawText = (hideEl.innerText || hideEl.textContent || "").replace(/\s+/g, " ").trim();
    let source = "";
    const headingEl = hideEl.querySelector("h1, h2, h3, h4");
    if (headingEl) source = (headingEl.innerText || headingEl.textContent || "").replace(/\s+/g, " ").trim();

    let title = "";
    let detailToggleEl = null;
    const actionBtnSet = new Set(Object.values(mapped).filter(Boolean));
    for (const b of effectiveButtons) {
      if (actionBtnSet.has(b)) continue;
      const t = buttonText(b).replace(/\s+/g, " ").trim();
      if (DETAIL_TOGGLE_WORDS_RE.test(t)) {
        if (!detailToggleEl) detailToggleEl = b;
        continue;
      }
      if (t.length >= 4) {
        title = t;
        detailToggleEl = b;
        break;
      }
    }

    let commandText = "";
    let detailText = "";
    const codeNodes = [...hideEl.querySelectorAll("pre, code")];
    if (codeNodes.length > 0) {
      commandText = codeNodes.map((n) => (n.innerText || n.textContent || "").replace(/\s+/g, " ").trim()).filter(Boolean).join("\n").slice(0, 2400);
      detailText = commandText.slice(0, 220);
    }

    let cleanBody = rawText;
    if (source) cleanBody = cleanBody.replace(source, " ");
    if (title) cleanBody = cleanBody.replace(title, " ");
    for (const b of effectiveButtons) {
      const lbl = buttonText(b);
      if (lbl) cleanBody = cleanBody.replace(lbl, " ");
    }
    cleanBody = cleanBody.replace(BOILERPLATE_RE, " ").replace(/\s+/g, " ").trim();

    if (!title) title = cleanBody.slice(0, 88) || "Gemini 网页请求操作确认";
    if (!detailText && cleanBody && cleanBody !== title) detailText = cleanBody.slice(0, 180);

    const isGemBanner = Boolean(hideEl.querySelector(GEM_BANNER_TITLE_SELECTOR) && hideEl.querySelector(GEM_BANNER_DESC_SELECTOR));
    const risky = RISKY_TEXT_RE.test(rawText) || RISKY_TEXT_RE.test(title);
    const fingerprint = `${location.pathname}|${match.labels.slice().sort().join(",")}|${rawText.slice(0, 180)}`;

    detected.push({
      fingerprint,
      choices: match.choices,
      source,
      isGemBanner,
      title,
      detailText,
      commandText,
      detailToggleEl,
      summary: rawText.slice(0, 140),
      risky,
      buttons: mapped,
      cardEl: match.cardEl,
      hideEl,
    });
  }
  return detected;
}

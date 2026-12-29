globalThis.memoryManaged = true;
// Normalize only explicitly safe query parameters (such as Gemini's ?pageId=none)
// while continuing to reject temporary chats and arbitrary unknown query strings.
globalThis.memoryCanonicalUrl = function (raw, continuous = true) {
  try {
    const u = new URL(raw);
    if (u.protocol !== "https:" || u.username || u.password || u.hash) return null;
    const gemini = u.origin === "https://gemini.google.com" &&
      /^\/(?:u\/\d+\/)?(?:app(?:\/[\w-]+)?|gem\/[\w-]+(?:\/[\w-]+)?)$/.test(u.pathname);
    const gpt = u.origin === "https://chatgpt.com" &&
      /^\/(?:c\/[\w-]+|g\/[\w-]+\/(?:project|c\/[\w-]+)|g\/g-[\w-]+)?$/.test(u.pathname);
    if (!gemini && !gpt) return null;
    if (!u.search) return u.origin + u.pathname;
    if (!continuous) return null;
    const allowed = gemini ? new Set(["pageId", "hl", "pli", "authuser"]) : new Set(["model", "hints", "oai-dm", "src"]);
    for (const key of u.searchParams.keys()) {
      if (!allowed.has(key)) return null;
    }
    return u.origin + u.pathname;
  } catch {
    return null;
  }
};
// Never derive account identity from message bodies, tab numbers or menu entries.
globalThis.memoryGeminiIdentity = function () {
  if (location.origin !== "https://gemini.google.com") return null;
  const controls = [...document.querySelectorAll('a[href^="https://accounts.google.com/"][aria-label]')]
    .filter(el => !el.closest('user-query, model-response, [role="menu"], [role="dialog"]') &&
      /Google (Account|账号|帐号)/i.test(el.getAttribute("aria-label")));
  const headers = controls.filter(el => el.matches('[role="button"]') &&
    !el.closest('main, [role="main"], side-navigation-content'));
  const footers = [...document.querySelectorAll(
    'sidenav-mavatar-footer a[gem-open-account-menu][href^="https://accounts.google.com/"]'
  )].filter(el => !el.closest('user-query, model-response, [role="menu"], [role="dialog"]'));
  if (headers.length > 1 || footers.length > 1 || (!headers.length && !footers.length)) return null;
  const header = headers[0] || null;
  const visible = el => el.getClientRects().length &&
    el.checkVisibility({opacityProperty:true, visibilityProperty:true});
  // Gemini hides the header link inside a visible container on conversation
  // pages, or renders only the sidebar account footer in newer layouts.
  if (header && !visible(header) && !(footers.length && (visible(header.parentElement) || visible(footers[0])) &&
      /^\/(?:u\/\d+\/)?(?:app(?:\/[\w-]+)?|gem\/[\w-]+(?:\/[\w-]+)?)$/.test(location.pathname))) return null;
  if (!header && !visible(footers[0])) return null;
  function address(el) {
    let label = el.getAttribute("aria-label");
    if (!label && el === footers[0]) {
      // Only trust the account control's own accessibility labels, never a
      // matching email elsewhere on the page or inside the conversation.
      const footer = el.closest("sidenav-mavatar-footer");
      const labels = (el.getAttribute("aria-labelledby") || "").trim().split(/\s+/)
        .map(id => document.getElementById(id));
      if (labels.some(node => !node || !footer.contains(node) ||
          node.closest('user-query, model-response, [role="menu"], [role="dialog"]'))) return null;
      label = labels.map(node => node.textContent).join(" ");
    }
    const emails = label.match(/[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/gi);
    return emails?.length === 1 ? emails[0].toLowerCase() : null;
  }
  if (!header) return address(footers[0]);
  const email = address(header);
  return email && (!footers.length || address(footers[0]) === email) ? email : null;
};
// Only the visible sidebar control is stable across SPA navigation. The
// hidden compact menu can switch avatar providers after sending a message.
globalThis.memoryChatGPTIdentity = function () {
  if (location.origin !== "https://chatgpt.com") return null;
  const controls = [...document.querySelectorAll('aside button[aria-haspopup="menu"][aria-label]')]
    .filter(e => !e.closest('main,[role="main"],[role="menu"],[role="dialog"]') &&
      /^(打开个人资料菜单|開啟個人資料選單|Open profile menu)$/i.test(e.ariaLabel));
  const visible = controls.filter(e => e.getClientRects().length &&
    e.checkVisibility({opacityProperty:true,visibilityProperty:true}));
  if (visible.length !== 1) return null;
  const panel = visible[0].parentElement;
  const images = panel.querySelectorAll("img[src]");
  if (images.length !== 1) return null;
  const avatar = new URL(images[0].src);
  if (!["https://lh3.googleusercontent.com", "https://cdn.auth0.com"].includes(avatar.origin)) return null;
  const label = panel.innerText.trim();
  if (!label || label.length > 150 || label.split("\n")[0].trim().length < 2) return null;
  return JSON.stringify([avatar.origin + avatar.pathname.split("=")[0], label]);
};
// Follow the accessible controls from the visible sidebar, never an email
// in a chat, another menu, or a list of candidate workspaces.
globalThis.memoryChatGPTMenu = function () {
  const visible = e => e?.getClientRects().length &&
    e.checkVisibility({opacityProperty:true, visibilityProperty:true});
  const linked = e => {
    const menu = document.getElementById(e.getAttribute("aria-controls"));
    return menu?.matches('[role="menu"]') && menu.getAttribute("aria-labelledby") === e.id &&
      !menu.closest("main,[role=main]") && visible(menu) ? menu : null;
  };
  const buttons = [...document.querySelectorAll('aside button[aria-expanded=true][aria-controls]')]
    .filter(e => visible(e) && /^(打开个人资料菜单|開啟個人資料選單|Open profile menu)$/i.test(e.ariaLabel));
  const parent = buttons.length === 1 && linked(buttons[0]);
  if (!parent) return null;
  const triggers = [...parent.querySelectorAll('[role=menuitem][aria-haspopup=menu][aria-expanded=true]')]
    .filter(e => visible(e) && e.querySelector("img"));
  if (!triggers.length) return null;
  const menu = triggers.length === 1 && linked(triggers[0]);
  if (!menu) return false;
  const items = [...menu.querySelectorAll('[role=menuitem]')].filter(visible);
  const accounts = items.filter(e => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(e.innerText.trim()));
  const spaces = items.filter(e => e.getAttribute("aria-current") === "true");
  if (!accounts.length || spaces.length !== 1 || accounts.includes(spaces[0])) return false;
  // The account switcher lists each email followed by its workspaces. Two
  // different accounts can both have a workspace called Personal.
  const selected = spaces[0];
  const account = accounts.filter(e => items.indexOf(e) < items.indexOf(selected)).pop();
  if (!account || account.parentElement !== selected.parentElement ||
      accounts.some(e => e.parentElement !== account.parentElement) ||
      items.some(e => e.innerText.includes("@") && !accounts.includes(e))) return false;
  const next = accounts[accounts.indexOf(account) + 1];
  const group = items.slice(items.indexOf(account) + 1, next ? items.indexOf(next) : items.length);
  const name = selected.innerText.trim();
  if (!name || name.length > 150 || group.filter(e => e.innerText.trim() === name).length !== 1) return false;
  return JSON.stringify([account.innerText.trim().toLowerCase(), name]);
};
globalThis.memoryDigest = async function (email) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(email));
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2,"0")).join("");
};
function memoryCleanMetaText(raw, limit = 180) {
  if (typeof raw !== "string") return null;
  if (/\[ctx_inject/i.test(raw)) return null;
  const cleaned = raw.replace(/[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g, " ")
    .replace(/\s+/g, " ").trim();
  return cleaned ? cleaned.slice(0, limit) : null;
}
function memoryContainerName(selectors, inMessage, paths) {
  for (const selector of selectors) {
    const names = new Set();
    for (const el of document.querySelectorAll?.(selector) || []) {
      if (inMessage(el) || el.closest?.('[hidden], [aria-hidden="true"], [contenteditable="true"]')) continue;
      const link = el.closest?.("a[href]");
      if (link) {
        if (link.origin !== location.origin || !paths.includes(link.pathname)) continue;
      } else if (el.closest?.("aside, side-navigation-content")) continue;
      const name = memoryCleanMetaText(el.innerText || el.textContent || "", 120);
      if (name) names.add(name);
    }
    if (names.size === 1) return names.values().next().value;
  }
  return null;
}
globalThis.memoryChatGPTContext = function () {
  if (location.origin !== "https://chatgpt.com") return null;
  const u = new URL(location.href);
  const path = u.pathname;
  let gizmoId = null, externalId = null, containerType = null;
  const gMatch = /^\/g\/([\w-]+)\/(?:project|c\/([\w-]+))$/.exec(path);
  if (gMatch) {
    gizmoId = gMatch[1];
    externalId = gMatch[2] || null;
  } else {
    const gOnly = /^\/g\/(g-[\w-]+)$/.exec(path);
    if (gOnly) gizmoId = gOnly[1];
    else {
      const cMatch = /^\/c\/([\w-]+)$/.exec(path);
      if (cMatch) externalId = cMatch[1];
    }
  }
  if (gizmoId) {
    containerType = (gizmoId.startsWith("g-p-") || path.endsWith("/project")) ? "chatgpt_project" : "custom_gpt";
  }
  const inMessage = el => !!el?.closest?.(
    'main [data-message-author-role], main [data-accepted-prompt-id], main [data-chatgpt-assistant-response], [role="menu"], [role="dialog"]'
  );
  let containerName = null;
  if (gizmoId) {
    const selectors = [
      `[data-testid="project-title"]`,
      `[data-testid="gizmo-title"]`,
      `header a[href^="/g/${gizmoId}"]`,
      `aside a[href="/g/${gizmoId}/project"]`,
      `aside a[href^="/g/${gizmoId}"]`,
      `a[href="/g/${gizmoId}/project"]`,
      `a[href="/g/${gizmoId}"]`,
    ];
    containerName = memoryContainerName(selectors, inMessage, [`/g/${gizmoId}`, `/g/${gizmoId}/project`]);
  }
  let model = memoryCleanMetaText(u.searchParams.get("model"), 80);
  if (!model) {
    const modelEl = document.querySelector?.(
      'main [data-message-model-slug], [data-testid="model-switcher-dropdown-button"], button[data-testid*="model-switcher"]'
    );
    if (modelEl) {
      const rawModel = modelEl.getAttribute?.("data-message-model-slug") ||
        (!inMessage(modelEl) ? (modelEl.textContent || modelEl.innerText || "") : "");
      model = memoryCleanMetaText(rawModel, 80);
    }
  }
  const features = [];
  if (containerType === "chatgpt_project") features.push("project");
  else if (containerType === "custom_gpt") features.push("custom_gpt");
  if (document.querySelector?.('[data-testid*="canvas" i], .canmore-panel, [data-canmore]')) features.push("canvas");
  if (u.searchParams.get("hints") === "research" ||
      document.querySelector?.('[data-testid*="deep-research" i], [data-testid*="research-report" i]'))
    features.push("deep_research");
  if (document.querySelector?.('main pre code, [data-testid*="code-interpreter" i]')) features.push("code");
  if (document.querySelector?.('main [data-testid*="attachment" i], main [data-accepted-prompt-id] img, main [data-message-author-role] img'))
    features.push("attachments");
  const sourceUrl = globalThis.memoryCanonicalUrl?.(location.href, true) || null;
  const meta = {};
  if (gizmoId) meta.gizmo_id = gizmoId;
  if (containerType === "chatgpt_project" && containerName) meta.project_name = containerName;
  const out = {platform: "chatgpt"};
  if (externalId) out.raw_external_id = externalId;
  if (gizmoId) { out.container_id = gizmoId; out.container_type = containerType; }
  if (containerName) out.container_name = containerName;
  if (model) out.model = model;
  if (sourceUrl) out.source_url = sourceUrl;
  if (features.length) out.features = features;
  if (Object.keys(meta).length) out.meta = meta;
  return out;
};
globalThis.memoryGeminiContext = function () {
  if (location.origin !== "https://gemini.google.com") return null;
  const u = new URL(location.href);
  const slotMatch = /^\/u\/(\d+)\//.exec(u.pathname);
  const normPath = u.pathname.replace(/^\/u\/\d+(?=\/)/, "");
  let gemId = null, externalId = null;
  const gemMatch = /^\/gem\/([\w-]+)(?:\/([\w-]+))?$/.exec(normPath);
  if (gemMatch) {
    gemId = gemMatch[1];
    externalId = gemMatch[2] || null;
  } else {
    const appMatch = /^\/app\/([\w-]+)$/.exec(normPath);
    if (appMatch) externalId = appMatch[1];
  }
  const inMessage = el => !!el?.closest?.('user-query, model-response, [role="menu"], [role="dialog"]');
  let gemName = null;
  if (gemId) {
    const selectors = [
      `[data-test-id="gem-name"]`,
      `bot-info .bot-name`,
      `.gem-header-title`,
      `.gem-title`,
      `side-navigation-content a[href*="/gem/${gemId}"]`,
      `a[href*="/gem/${gemId}"]`,
    ];
    const paths = [`/gem/${gemId}`];
    if (slotMatch) paths.push(`/u/${slotMatch[1]}/gem/${gemId}`);
    gemName = memoryContainerName(selectors, inMessage, paths);
  }
  let model = null;
  const modeEl = document.querySelector?.(
    '[data-test-id="bard-mode-menu-button"], bard-mode-switcher button, [data-testid="model-selector"]'
  );
  if (modeEl && !inMessage(modeEl)) {
    model = memoryCleanMetaText(modeEl.textContent || modeEl.innerText || "", 80);
  }
  const features = [];
  if (gemId) features.push("gem");
  const hasCanvas = !!document.querySelector?.('immersive-panel, canvas-panel, [data-test-id="canvas-panel"], code-immersive-panel');
  if (hasCanvas) features.push("canvas");
  const hasResearch = !!document.querySelector?.('deep-research-immersive-panel, [data-test-id="deep-research-report"], research-report');
  if (hasResearch) features.push("deep_research");
  if (document.querySelector?.('main user-query img, main user-query gem-attachment, main user-query .filename-label'))
    features.push("attachments");
  const canvasTitles = [];
  if (hasCanvas) {
    for (const el of document.querySelectorAll?.('immersive-panel h1, [data-test-id="canvas-title"]') || []) {
      if (inMessage(el)) continue;
      const t = memoryCleanMetaText(el.textContent || el.innerText || "", 120);
      if (t && !canvasTitles.includes(t)) canvasTitles.push(t);
      if (canvasTitles.length >= 5) break;
    }
  }
  const canonical = globalThis.memoryCanonicalUrl?.(location.href, true) || null;
  const sourceUrl = canonical ? canonical.replace(/^https:\/\/gemini\.google\.com\/u\/\d+\/(app|gem)(?=\/|$)/, "https://gemini.google.com/$1") : null;
  const meta = {};
  if (gemId) meta.gem_id = gemId;
  if (gemName) meta.gem_name = gemName;
  if (slotMatch) meta.account_slot = slotMatch[1];
  if (canvasTitles.length) meta.canvas_titles = canvasTitles;
  if (hasResearch) meta.deep_research = true;
  const out = {platform: "gemini"};
  if (externalId) out.raw_external_id = externalId;
  if (gemId) { out.container_id = gemId; out.container_type = "gemini_gem"; }
  if (gemName) out.container_name = gemName;
  if (model) out.model = model;
  if (sourceUrl) out.source_url = sourceUrl;
  if (features.length) out.features = features;
  if (Object.keys(meta).length) out.meta = meta;
  return out;
};

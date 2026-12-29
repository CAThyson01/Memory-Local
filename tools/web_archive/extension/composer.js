// Runs in the extension's isolated world. No listeners or persistent draft cache.
globalThis.memorySelector = location.origin === "https://chatgpt.com" ?
  '#prompt-textarea, textarea#mobile-composer-prompt[data-mobile-composer-prompt], .ProseMirror[role="textbox"][data-composer-markdown]' :
  location.origin === "https://gemini.google.com" ?
    'rich-textarea .ql-editor, rich-textarea textarea, main [role="textbox"][data-lexical-editor="true"][aria-multiline="true"][data-test-id]' : null;
// Keep the action near the edge of the viewport, away from both the draft
// and the site's own send controls. A new chat can start with a centred form.
globalThis.memoryPositionPanel = function (panel) {
  if (!panel?.isConnected) return;
  const field = [...document.querySelectorAll(globalThis.memorySelector)].find(el => el.getClientRects().length);
  const box = field?.getBoundingClientRect();
  let top = 68, bottom = innerHeight - 12;
  if (box && box.right > innerWidth - 448 && box.bottom > 0 && box.top < innerHeight) {
    const above = box.top - 24, below = innerHeight - box.bottom - 24;
    if (above >= below) {
      bottom = Math.max(60, above);
      if (bottom < 360) top = 8;
    } else top = Math.max(8, Math.ceil(box.bottom) + 24);
  }
  panel.style.top = top + "px";
  panel.style.setProperty("--memory-room", Math.max(80, bottom - top - 94) + "px");
};
globalThis.memorySendGesture = function (e, live) {
  if (!live || !e.isTrusted || e.defaultPrevented || e.isComposing || e.shiftKey || e.altKey ||
      e.ctrlKey || e.metaKey || document.visibilityState !== "visible") return false;
  if (e.type === "keydown")
    return e.key === "Enter" && !e.repeat && e.keyCode !== 229 && e.target === live &&
      live.getAttribute("aria-expanded") !== "true";
  const button = e.target.closest?.("button");
  if (!button || button.disabled) return false;
  if (button.matches('button[data-testid="send-button"], button.send-button, button[data-test-id="send-button"]'))
    return true;
  const label = button.getAttribute("aria-label");
  return location.hostname === "gemini.google.com" ?
    /^(发送|发送提示|发送消息|提交|Send|Send prompt|Send message|Submit)$/i.test(label) && live.closest("rich-textarea") &&
      button.closest("div:has(rich-textarea)")?.contains(live) :
    location.hostname === "chatgpt.com" && /^(发送|发送消息|Send|Send message|Send prompt)$/i.test(label) &&
      live.closest("form")?.contains(button);
};
globalThis.memorySendButton = function (live) {
  if (!live || !live.isConnected) return null;
  const usable = btn => btn && btn.isConnected && !btn.disabled &&
    btn.getAttribute("aria-disabled") !== "true" &&
    btn.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const direct = document.querySelectorAll(
    'button[data-testid="send-button"], button.send-button, button[data-test-id="send-button"]'
  );
  for (const btn of direct) if (usable(btn)) return btn;
  const scope = location.hostname === "gemini.google.com"
    ? (live.closest("div:has(rich-textarea)") || live.closest("main") || document)
    : (live.closest("form") || document);
  const pattern = location.hostname === "gemini.google.com"
    ? /^(发送|发送提示|发送消息|提交|Send|Send prompt|Send message|Submit)$/i
    : /^(发送|发送消息|Send|Send message|Send prompt)$/i;
  for (const btn of scope.querySelectorAll("button[aria-label]")) {
    if (pattern.test(btn.getAttribute("aria-label") || "") && usable(btn)) return btn;
  }
  return null;
};
globalThis.memoryDescribePacket = function (combined, zh) {
  const isZh = typeof zh === "boolean" ? zh : (globalThis.navigator?.language || "").toLowerCase().startsWith("zh");
  const tr = (cn, en) => isZh ? cn : en;
  try {
    const line = combined.split("\n\nCurrent user request:\n")[0].split("\n").pop();
    const data = JSON.parse(line);
    const count = Array.isArray(data?.messages) ? data.messages.length : 0;
    const prof = Array.isArray(data?.profile) ? data.profile.length : 0;
    const label = globalThis.memorySourceName(data.source, isZh);
    const ctx = typeof (data.container || data.container_name || data.workspace) === "string"
      ? (data.container || data.container_name || data.workspace).trim() : "";
    const ctxNote = ctx ? ` (${ctx.slice(0, 24)})` : "";
    if (count && label) return tr(`已附带 ${count} 条 · 来自 ${label}${ctxNote}${prof ? " + 偏好" : ""}`, `Attached ${count} from ${label}${ctxNote}${prof ? " + profile" : ""}`);
    if (count) return tr(`已附带 ${count} 条记忆${prof ? " + 偏好" : ""}`, `Attached ${count} ${count === 1 ? "memory" : "memories"}${prof ? " + profile" : ""}`);
    if (prof) return tr(`已附带 ${prof} 条个人偏好`, `Attached ${prof} profile ${prof === 1 ? "note" : "notes"}`);
  } catch {}
  return tr("已自动附带相关记忆", "Attached related memory");
};
globalThis.memoryInstallRestoreGuard = function (live, draft, combined, triggerEvent) {
  if (!live || !live.isConnected) return;
  const readValue = editor => {
    if (editor instanceof HTMLTextAreaElement) return editor.value;
    const blocks = [...editor.childNodes];
    if (blocks.every((node, i) => node.nodeName === "P" || node.nodeName === "DIV" ||
        (i === 0 && node.nodeType === Node.TEXT_NODE)))
      return blocks.map(p => p.innerHTML === "<br>" ? "" : p.innerText ?? p.textContent).join("\n");
    return editor.innerText;
  };
  const guard = new AbortController();
  function restore() {
    if (guard.signal.aborted) return;
    guard.abort();
    if (globalThis.memoryRestoreDraft === restore) delete globalThis.memoryRestoreDraft;
    if (!live.isConnected || readValue(live) !== combined) return;
    globalThis.memoryRestoring = true;
    try {
      if (live instanceof HTMLTextAreaElement) {
        live.setRangeText("", 0, combined.length - draft.length, "preserve");
        live.dispatchEvent(new InputEvent("input", {bubbles:true, inputType:"deleteContentBackward"}));
      } else {
        const focused = document.activeElement;
        live.focus({preventScroll:true});
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(live);
        sel.removeAllRanges();
        sel.addRange(range);
        document.execCommand("insertText", false, draft);
        if (focused !== live) focused?.focus({preventScroll:true});
      }
    } finally {
      globalThis.memoryRestoring = false;
    }
  }
  const gopts = {capture:true, signal:guard.signal};
  const beforeEdit = ev => {
    if (ev !== triggerEvent && ev.isTrusted && live.contains(ev.target)) restore();
  };
  addEventListener("keydown", beforeEdit, gopts);
  addEventListener("compositionstart", beforeEdit, gopts);
  addEventListener("beforeinput", beforeEdit, gopts);
  addEventListener("pagehide", restore, gopts);
  addEventListener("visibilitychange", restore, gopts);
  globalThis.navigation?.addEventListener("currententrychange", restore, gopts);
  globalThis.memoryRestoreDraft = restore;
  setTimeout(restore, 350);
};
globalThis.memorySourceName = function (source, zh) {
  if (source === "adapter:handoff") return zh ? "项目交接" : "Project handoff";
  const key = /^(?:web:|adapter:coding-chat:)([a-z]+)(?:$|:)/.exec(source)?.[1];
  return ({chatgpt:"ChatGPT", gemini:"Gemini", codex:"Codex", claude:"Claude Code",
    antigravity:"Antigravity", opencode:"OpenCode"})[key] || "";
};
// Render the exact excerpts as text, without turning an old response into
// markup or presenting an assistant's suggestion as a user correction.
globalThis.memoryRenderAttachment = function (container, packet, full, zh) {
  const tr = (cn, en) => zh ? cn : en;
  container.replaceChildren();
  function row(label, text) {
    const heading = document.createElement("div"), quote = document.createElement("div");
    heading.style.cssText = "font:500 12px/1.5 system-ui;opacity:.75";
    heading.textContent = label;
    quote.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere;margin:2px 0 12px";
    quote.textContent = text;
    container.append(heading, quote);
  }
  const messages = Array.isArray(packet?.messages) ? packet.messages : [];
  const source = globalThis.memorySourceName(packet?.source, zh);
  const ctxParts = [];
  const cName = packet?.container || packet?.container_name || packet?.workspace;
  if (typeof cName === "string" && cName.trim()) {
    const cLabel = packet?.container_type === "gemini_gem" ? "Gem"
      : packet?.container_type === "custom_gpt" ? "GPT"
      : (packet?.container_type === "workspace" || String(packet?.source || "").startsWith("adapter:coding-chat"))
        ? tr("工作区", "Workspace") : tr("项目", "Project");
    ctxParts.push(cLabel + (zh ? "：" : ": ") + cName.trim());
  }
  if (typeof packet?.branch === "string" && packet.branch.trim()) {
    ctxParts.push(tr("分支：", "Branch: ") + packet.branch.trim());
  }
  if (typeof packet?.model === "string" && packet.model.trim()) {
    ctxParts.push(tr("模型：", "Model: ") + packet.model.trim());
  }
  if (ctxParts.length) {
    const badge = document.createElement("div");
    badge.style.cssText = "font:500 12px/1.4 system-ui;opacity:.85;margin-bottom:8px;padding:4px 8px;border-radius:6px;background:#8799991f";
    badge.textContent = ctxParts.join(" · ");
    container.append(badge);
  }
  const correction = /later user correction/.test(packet?.coverage);
  const updated = message => message?.role === "user" &&
    (message.local_note === true || (correction && message === messages.at(-1)));
  const dates = new Intl.DateTimeFormat(zh ? "zh-CN" : "en", {year:"numeric", month:"short", day:"numeric"});
  for (const item of [...messages].sort((a,b) => Number(updated(b)) - Number(updated(a)))) {
    if (typeof item?.text !== "string") continue;
    const date = item.timestamp && new Date(item.timestamp);
    const role = updated(item) ? (item.local_note ? tr("本机更正", "Local correction") :
      tr("后续更正", "Later correction")) : item.role === "user" ? tr("我", "You") : tr("助手", "Assistant");
    const label = [role, item.local_note ? "" : source, date && Number.isFinite(+date) && dates.format(date),
      item.truncated && tr("节选", "Excerpt")].filter(Boolean).join(" · ");
    row(label, item.text);
  }
  for (const item of Array.isArray(packet?.profile) ? packet.profile : []) {
    if (typeof item?.name === "string" && typeof item.value === "string")
      row(tr("个人记忆 · ", "Profile · ") + item.name, item.value);
  }
  const details = document.createElement("details"), summary = document.createElement("summary");
  summary.textContent = tr("查看完整发送内容", "View full message");
  summary.style.cssText = "cursor:pointer;font-size:12px;opacity:.85";
  const raw = document.createElement("div");
  raw.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.5 monospace;margin-top:6px";
  raw.textContent = full;
  details.append(summary, raw);
  if (!container.childElementCount) details.open = true;
  container.append(details);
};
globalThis.memoryComposer = function (url, expected, combined, expires, versions) {
  const read = expected === null;
  const reject = read ? null : false;
  if (window !== top || location.href !== url ||
      (globalThis.memoryManaged && !globalThis.memoryAccount?.())) return reject;
  const selector = globalThis.memorySelector;
  if (!selector) return reject;
  const find = () => {
    const fields = [...document.querySelectorAll(selector)].filter(el =>
      el.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
      el.getClientRects().length && !el.closest('[inert], [aria-disabled="true"]') &&
      (el instanceof HTMLTextAreaElement ? !el.readOnly && !el.matches(":disabled") : el.isContentEditable));
    return fields.length === 1 ? fields[0] : null;
  };
  const field = find();
  if (!field) return reject;
  const textarea = field instanceof HTMLTextAreaElement;
  // Chromium innerText adds a second newline between adjacent paragraphs.
  const value = (editor = field) => {
    if (editor instanceof HTMLTextAreaElement) return editor.value;
    const blocks = [...editor.childNodes];
    if (blocks.every((node, i) => node.nodeName === "P" || node.nodeName === "DIV" ||
        (i === 0 && node.nodeType === Node.TEXT_NODE)))
      return blocks.map(p => p.innerHTML === "<br>" ? "" : p.innerText ?? p.textContent).join("\n");
    return editor.innerText;
  };
  const draft = value();
  if (!draft.trim() || draft.length > 4000 || /\[ctx_inject/i.test(draft)) return reject;
  if (read) return draft;
  if (expected !== draft || typeof combined !== "string" || !combined.endsWith(draft) ||
      combined === draft || (textarea && field.maxLength >= 0 && combined.length > field.maxLength))
    return false;
  if (expires !== undefined) {
    if (!Number.isInteger(expires) || Date.now() >= expires * 1000 ||
        !combined.startsWith("[CTX_INJECT ") || !combined.endsWith("\nCurrent user request:\n" + draft))
      return false;
    let activeDraft = draft;
    let activeCombined = combined;
    const prefix = combined.slice(0, -draft.length);
    globalThis.clearMemoryPreview?.();
    const panel = document.createElement("div");
    panel.setAttribute("data-memory-preview", "");
    panel.style.cssText = "position:fixed;right:16px;top:68px;z-index:2147483646";
    const shadow = panel.attachShadow({mode:"closed"});
    const style = document.createElement("style");
    style.textContent = `
      :host {color-scheme:light dark}
      section {background:Canvas;color:CanvasText;border:1px solid #87999970;border-radius:14px;
        box-shadow:0 2px 12px #0001;font:13px/1.5 system-ui;max-width:min(410px,85vw)}
      header {display:flex;align-items:center;justify-content:space-between}
      button {font:inherit;color:inherit;background:none;border:0;cursor:pointer;padding:8px 12px}
      header button:last-child {white-space:nowrap}
      button:hover {text-decoration:underline}
      article {overflow-wrap:anywhere;overflow:auto;max-height:min(46vh,var(--memory-room,46vh));
        padding:10px 14px;margin:0 0 4px;border-block:1px solid #87999945}
      footer {display:flex;justify-content:flex-end;padding:0 6px 6px}
      footer button {font-size:12px;opacity:.85;padding:4px 8px}
    `;
    const section = document.createElement("section"), header = document.createElement("header");
    const toggle = document.createElement("button"), dismiss = document.createElement("button");
    let zh = (globalThis.navigator?.language || "").toLowerCase().startsWith("zh");
    const tr = (zhText, enText) => zh ? zhText : enText;
    let data;
    try {
      const line = combined.split("\n\nCurrent user request:\n")[0].split("\n").pop();
      data = JSON.parse(line);
    } catch {}
    const describePreview = () => {
      if (data) {
        const count = Array.isArray(data?.messages) ? data.messages.length : 0;
        const prof = Array.isArray(data?.profile) ? data.profile.length : 0;
        const label = globalThis.memorySourceName(data.source, zh);
        const ctx = typeof (data.container || data.container_name || data.workspace) === "string"
          ? (data.container || data.container_name || data.workspace).trim() : "";
        const ctxNote = ctx ? ` (${ctx.slice(0, 24)})` : "";
        if (count && label) return tr(`将附带 ${count} 条 · 来自 ${label}${ctxNote}${prof ? " + 偏好" : ""}`, `Attach ${count} from ${label}${ctxNote}${prof ? " + profile" : ""}`);
        if (count) return tr(`将附带 ${count} 条记忆${prof ? " + 偏好" : ""}`, `Attach ${count} ${count === 1 ? "memory" : "memories"}${prof ? " + profile" : ""}`);
        if (prof) return tr(`将附带 ${prof} 条个人偏好`, `Attach ${prof} profile ${prof === 1 ? "note" : "notes"}`);
      }
      return tr("随问题发送记忆", "Attach memory");
    };
    const preview = document.createElement("article");
    preview.hidden = true;
    const footer = document.createElement("footer");
    let priv = null;
    if (globalThis.memoryManaged && globalThis.memorySetPrivateChat) {
      priv = document.createElement("button");
      priv.onclick = e => {
        if (!e.isTrusted || location.href !== url) return;
        clear();
        void globalThis.memorySetPrivateChat(true);
      };
      footer.append(priv);
    }
    const applyLabels = () => {
      const collapsedLabel = describePreview() + " ▸";
      toggle.textContent = preview.hidden ? collapsedLabel : tr("将附带的记忆 ▾", "Attached memory ▾");
      dismiss.textContent = tr("本次不用", "Skip");
      dismiss.setAttribute("aria-label", tr("此次不附带记忆", "Skip memory for this message"));
      dismiss.title = tr("仅跳过这次引用，仍会保存对话", "Skip this attachment only. Chat saving stays on.");
      if (priv) priv.textContent = tr("这次私聊（不保存、不引用）", "Private chat (don't save or recall)");
      if (preview.hidden) preview.replaceChildren();
      else globalThis.memoryRenderAttachment(preview, data, activeCombined, zh);
    };
    applyLabels();
    const updateLocale = val => {
      const nextZh = (val === "zh-CN" || val === "en")
        ? val === "zh-CN"
        : (globalThis.navigator?.language || "").toLowerCase().startsWith("zh");
      if (nextZh !== zh) {
        zh = nextZh;
        applyLabels();
      }
    };
    chrome.storage?.local?.get?.("language").then(s => updateLocale(s?.language)).catch(() => {});
    const onLanguageChange = (changes, area) => {
      if (area === "local" && changes.language) updateLocale(changes.language.newValue);
    };
    chrome.storage?.onChanged?.addListener?.(onLanguageChange);
    toggle.setAttribute("aria-expanded", "false");
    header.append(toggle, dismiss);
    section.append(header, preview);
    if (priv) section.append(footer);
    shadow.append(style, section);
    toggle.onclick = () => {
      preview.hidden = !preview.hidden;
      toggle.setAttribute("aria-expanded", String(!preview.hidden));
      applyLabels();
    };
    const controller = new AbortController();
    const options = {capture:true, signal:controller.signal};
    let monitor, checked = performance.now();
    // Gemini can replace its editor on hydration with an identical draft.
    // Resolve the unique live editor again and require the exact same question.
    function current() {
      // Site rerenders can remove or cover the panel while the window's
      // send listeners survive. Require a usable cancel button at send time.
      if (Date.now() >= expires * 1000 || (monitor && performance.now() - checked > 2500) ||
          !dismiss.isConnected ||
          !dismiss.checkVisibility({opacityProperty:true, visibilityProperty:true})) return false;
      const {x, y, width, height} = dismiss.getBoundingClientRect();
      return document.elementFromPoint(x + width / 2, y + height / 2) === panel &&
        globalThis.memoryComposer(url, null, null) === activeDraft;
    }
    const interval = setInterval(() => { if (!current()) clear(); }, 500);
    function clear() {
      if (controller.signal.aborted) return;
      controller.abort();
      chrome.storage?.onChanged?.removeListener?.(onLanguageChange);
      monitor?.disconnect();
      clearInterval(interval);
      panel.remove();
      globalThis.memoryRecallStatus?.("idle");
      delete globalThis.clearMemoryPreview;
      delete globalThis.memoryPreviewCovers;
    }
    globalThis.clearMemoryPreview = clear;
    globalThis.memoryPreviewCovers = text => {
      if (controller.signal.aborted || typeof text !== "string") return false;
      if (text === activeDraft) return true;
      if (text.startsWith(activeDraft) && /^[ \t?？!！。.,]+$/.test(text.slice(activeDraft.length))) {
        activeDraft = text;
        activeCombined = prefix + activeDraft;
        return true;
      }
      return false;
    };
    if (versions) {
      try {
        monitor = chrome.runtime.connect({name:"memory-preview"});
        monitor.onDisconnect.addListener(clear);
        monitor.onMessage.addListener(reply => {
          if (reply.status !== "current") return clear();
          checked = performance.now();
        });
        monitor.postMessage({url, versions});
      } catch { clear(); return false; }
    }
    dismiss.onclick = () => {
      clear();
      globalThis.memoryDismissDraft?.(url, activeDraft);
    };
    addEventListener("pagehide", clear, options);
    addEventListener("visibilitychange", clear, options);
    addEventListener("input", e => {
      if (!e.target.matches?.(selector)) return;
      if (globalThis.memoryPreviewCovers?.(globalThis.memoryComposer(url, null, null))) return;
      clear();
    }, options);
    addEventListener("compositionstart", clear, options);
    function attach(e) {
      if (e.type === "keydown" && e.key !== "Enter") return;
      const live = find();
      if (!globalThis.memorySendGesture(e, live)) return;
      const allowed = document.hasFocus() && current();
      const sendDraft = activeDraft, sendCombined = activeCombined;
      clear();
      if (!allowed) return globalThis.memoryRecallStatus?.("skipped");
      // The site's own trusted send gesture continues. Never click or submit.
      globalThis.memoryAttaching = true;
      try {
        if (!globalThis.memoryComposer(url, sendDraft, sendCombined)) return globalThis.memoryRecallStatus?.("skipped");
      } finally { globalThis.memoryAttaching = false; }
      globalThis.memoryInstallRestoreGuard(live, sendDraft, sendCombined, e);
    }
    addEventListener("keydown", attach, options);
    addEventListener("click", attach, options);
    document.body.append(panel);
    globalThis.memoryRecallStatus?.("preview");
    const position = () => globalThis.memoryPositionPanel(panel);
    addEventListener("resize", position, {signal:controller.signal});
    position();
    return true;
  }
  field.focus({preventScroll: true});
  if (document.activeElement !== field || location.href !== url || find() !== field ||
      value() !== expected) return false;
  // Prepend plain text through the editor's input path. Never replace the draft,
  // synthesize a keypress, click a button, or retry an uncertain insertion.
  if (textarea) field.setSelectionRange(0, 0);
  else window.getSelection().collapse(field, 0);
  const ok = document.execCommand("insertText", false, combined.slice(0, -draft.length)) &&
    location.href === url && field.isConnected && value() === combined;
  if (ok && document.activeElement === field) {
    if (textarea) field.setSelectionRange(combined.length, combined.length);
    else window.getSelection().collapse(field, field.childNodes.length);
  }
  return ok;
};

globalThis.startMemoryRecall = async function (continuous = false) {
  if (globalThis.stopMemoryRecall) return globalThis.stopMemoryRecall();
  const url = location.href;
  const send = data => chrome.runtime.sendMessage({url, auto: true, continuous,
    digest: globalThis.memoryAccount?.()?.digest, ...data});
  const controller = new AbortController();
  const {signal} = controller;
  let warming = false, timer, expiry, retry, revision = 0, composing = false, writing = false, dismissed = false;
  let pendingField, inFlight, inFlightDraft = null, inFlightPromise = null, nextLookup, lastKey, checking = false;
  let instantSend = false, replayingSend = false, lastWarmAt = 0;
  const emptyEditor = field => {
    const text = field.value ?? field.textContent ?? memoryComposer(url, null, null);
    return typeof text === "string" && !text.trim();
  };
  const status = (state, detail) => globalThis.memoryRecallStatus?.(state, detail);
  const onInstantChange = (changes, area) => {
    if (area === "local" && changes.instantSend) instantSend = changes.instantSend.newValue === true;
  };
  chrome.storage?.local?.get?.("instantSend").then(s => { instantSend = s?.instantSend === true; }).catch(() => {});
  chrome.storage?.onChanged?.addListener?.(onInstantChange);
  function cancel() {
    clearTimeout(timer);
    retry = nextLookup = null;
    if (checking) status("idle");
    checking = false;
    pendingField = null;
    revision++;
  }
  function stop(badge = "OFF") {
    if (signal.aborted) return;
    controller.abort();
    chrome.storage?.onChanged?.removeListener?.(onInstantChange);
    globalThis.clearMemoryPreview?.();
    cancel();
    if (badge === "ERR") status("error");
    clearInterval(expiry);
    delete globalThis.stopMemoryRecall;
    delete globalThis.memoryDismissDraft;
    send({badge}).catch(() => {});
  }
  globalThis.stopMemoryRecall = stop;
  globalThis.memoryDismissDraft = target => {
    if (target !== url) return;
    dismissed = true;
    cancel();
    status("skipped");
  };
  try {
    const authorization = send({});
    const listen = (type, fn) => addEventListener(type, fn, {capture: true, signal});
    listen("pagehide", () => stop());
    listen("visibilitychange", cancel);
    listen("focusout", e => {
      // A pointer click blurs the composer before the site's send event.
      if (!e.relatedTarget?.closest?.("button")) cancel();
    });
    function onSend(e) {
      if (replayingSend) return;
      if (!pendingField || composing || (e.type === "keydown" && e.key !== "Enter") ||
          !globalThis.memorySendGesture?.(e, pendingField)) return;
      // If a preview is already staged, composer.js handles the send synchronously.
      if (globalThis.clearMemoryPreview) return;
      if (!instantSend || !continuous || dismissed) {
        // Never hold or replay a send in preview-only mode. A late reply must not
        // stage a preview for the next message even if it contains the same text.
        cancel();
        status("late");
        return;
      }
      const field = pendingField;
      const draft = memoryComposer(url, null, null);
      const sendBtn = globalThis.memorySendButton?.(field);
      if (!draft || draft.trim().length < 3 || !sendBtn) {
        cancel();
        status("late");
        return;
      }
      // Seamless instant-send: wait up to 650ms for local recall, prepend if
      // ready, then submit through the site's enabled send button.
      e.preventDefault();
      e.stopImmediatePropagation();
      clearTimeout(timer);
      retry = nextLookup = null;
      pendingField = null;
      checking = true;
      const current = ++revision;
      status("attaching");
      const lookupPromise = (inFlight && inFlightDraft === draft && inFlightPromise)
        ? inFlightPromise
        : send({draft}).catch(() => null);
      const deadline = new Promise(resolve => setTimeout(() => resolve({status: "timeout"}), 650));
      void Promise.race([lookupPromise, deadline]).then(async reply => {
        checking = false;
        if (signal.aborted || current !== revision || !active() || !field.isConnected) return;
        let attachedDetail = null;
        if (!dismissed && document.hasFocus() && memoryComposer(url, null, null) === draft &&
            reply?.status === "draft" && Number.isInteger(reply.expires) &&
            Date.now() < reply.expires * 1000 && reply.text.startsWith("[CTX_INJECT ") &&
            reply.text.endsWith(draft) && !globalThis.memoryAlreadyShown?.(url, reply.text)) {
          writing = true;
          globalThis.memoryAttaching = true;
          let ok = false;
          try {
            ok = memoryComposer(url, draft, reply.text);
          } finally {
            writing = false;
            globalThis.memoryAttaching = false;
          }
          if (ok) {
            globalThis.memoryInstallRestoreGuard?.(field, draft, reply.text, e);
            attachedDetail = reply.text;
            status("attached", attachedDetail);
            send({badge: "ADD"}).catch(() => {});
            // Give ProseMirror / Quill one frame to flush the inserted context
            // before triggering the site's Send button.
            await new Promise(resolve => setTimeout(resolve, 25));
          }
        }
        if (!attachedDetail) {
          if (reply?.status === "timeout") status("late");
          else if (reply?.status === "empty") status("empty");
          else status("idle");
        }
        if (signal.aborted || current !== revision || !active() || !field.isConnected) return;
        const liveBtn = globalThis.memorySendButton?.(field) || sendBtn;
        if (liveBtn && liveBtn.isConnected && !liveBtn.disabled) {
          replayingSend = true;
          try {
            liveBtn.click();
          } finally {
            setTimeout(() => { replayingSend = false; }, 0);
          }
        }
      });
    }
    listen("keydown", onSend);
    listen("click", onSend);
    listen("compositionstart", () => { composing = true; cancel(); });
    listen("compositionend", e => { composing = false; schedule(e); });
    // Sites often clear an accepted message programmatically without an
    // input event. Inspect the next real edit *before* its first character.
    listen("beforeinput", e => {
      if (dismissed && e.isTrusted && e.target.matches?.(globalThis.memorySelector) &&
          emptyEditor(e.target)) dismissed = false;
    });
    listen("input", schedule);
    if (location.hostname === "gemini.google.com") {
      // Gemini can handle a trusted beforeinput by updating the editor DOM
      // itself. Only follow that edit if the usual input event never arrived.
      listen("beforeinput", e => {
        const field = e.target;
        if (!e.isTrusted || writing || composing || e.isComposing || globalThis.memoryRestoring || globalThis.memoryAttaching ||
            !/^(insert|delete)/.test(e.inputType) || !field.isContentEditable ||
            field !== document.activeElement || !field.matches(globalThis.memorySelector)) return;
        const before = revision;
        const observer = new MutationObserver(() => {
          observer.disconnect();
          if (signal.aborted || before !== revision || field !== document.activeElement) return;
          globalThis.clearMemoryPreview?.();
          schedule(e);
        });
        observer.observe(field, {childList:true, characterData:true, subtree:true});
        setTimeout(() => observer.disconnect(), 100);
      });
    }
    // Observe edits during host startup, but never read the field before approval.
    const grant = await authorization;
    if (signal.aborted) return;
    if (grant?.status !== "armed" || !Number.isInteger(grant.expires)) return stop("ERR");
    const active = () => !signal.aborted && location.href === url && Date.now() < grant.expires * 1000 &&
      (!continuous || !!globalThis.memoryAccount?.());
    if (!active()) return stop();
    expiry = setInterval(() => { if (!active()) stop(); }, 500);
    // Warm only a foreground, authorized document. Each short slice returns
    // the native port to queued drafts. No editor text crosses this path.
    if (continuous && grant.warm) {
      let remaining = 52, busy = false;
      const warm = async () => {
        if (busy || !remaining || !active() || document.hidden || !document.hasFocus()) return;
        warming = busy = true;
        lastWarmAt = Date.now();
        remaining--;
        const reply = await send({warm:true}).catch(() => null);
        if (!reply?.more || !remaining) {
          warming = false;
          remaining = 0;
          if (reply?.status === "warm") retry?.();
          else if (retry) cancel();
          retry = null;
        }
        if (remaining && active()) setTimeout(function nextWarm() {
          if (!remaining || !active()) return;
          if (inFlight) return setTimeout(nextWarm, 200);
          busy = false;
          void warm();
        }, 100);
      };
      listen("focus", warm);
      listen("focusin", e => {
        if (!e.target?.matches?.(globalThis.memorySelector) || warming || inFlight || !active()) return;
        if (Date.now() - lastWarmAt < 20000) return;
        lastWarmAt = Date.now();
        void send({warm:true}).catch(() => null);
      });
      void warm();
    }
    function schedule(e) {
      if (writing || globalThis.memoryRestoring || globalThis.memoryAttaching || !e.isTrusted) return;
      if (!composing && !e.isComposing && e.target?.matches?.(globalThis.memorySelector) &&
          globalThis.memoryPreviewCovers?.(memoryComposer(url, null, null))) return;
      cancel();
      if (composing || e.isComposing || e.inputType === "historyUndo" ||
          !e.target.matches(globalThis.memorySelector)) return;
      if (dismissed) {
        // Only a genuinely empty editor starts a new question. A temporary
        // duplicate or an oversized draft also fails the normal read guard.
        if (emptyEditor(e.target)) dismissed = false;
        return;
      }
      const field = e.target, current = revision;
      const ready = () => active() && !dismissed && current === revision && document.visibilityState === "visible" &&
        document.activeElement === field && field.isConnected && document.hasFocus();
      // Pasting a complete question, committing a CJK IME phrase, and finishing a
      // sentence need very little settling time. Debounce ordinary typing.
      const imeComplete = (e.type === "compositionend" || e.inputType === "insertCompositionText") &&
        typeof e.data === "string" && e.data.trim().length >= 3;
      const complete = e.inputType === "insertFromPaste" || e.inputType === "insertReplacementText" ||
        imeComplete ||
        (e.data && (/[?？!！。]\s*$/.test(e.data) || (e.inputType === "insertText" && e.data.length >= 8)));
      // A fixed short timeout sends every prefix for slower typists. Allow
      // room for the next key at their recent pace, without retaining text.
      const gap = e.timeStamp - lastKey;
      lastKey = e.timeStamp;
      const typing = gap > 0 && gap < 1000 ? Math.min(900, Math.max(100, Math.round(gap * 1.55))) : 120;
      const delay = complete ? 20 : (e.inputType || e.type === "compositionend" ? typing : 650);
      pendingField = field;
      timer = setTimeout(async function lookup() {
        await authorization.catch(() => null);
        if (signal.aborted || current !== revision) return;
        if (!ready()) return cancel();
        const draft = memoryComposer(url, null, null);
        if (!draft || draft.trim().length < 3) return cancel();
        checking = true;
        status("checking");
        // The native host is serialized across tabs. Keep at most one
        // outstanding request here and only the latest edit behind it.
        if (inFlight) {
          nextLookup = lookup;
          return;
        }
        inFlight = true;
        inFlightDraft = draft;
        const req = send({draft});
        inFlightPromise = req;
        try {
          const reply = await req;
          if (current !== revision) return;
          if (!ready() || memoryComposer(url, null, null) !== draft) return cancel();
          if (reply?.status === "empty") {
            // If the fast pass missed a middle chunk, retry once after the
            // background scan, only while the same draft is still focused.
            if (warming) {
              retry = () => {
                retry = null;
                if (ready() && memoryComposer(url, null, null) === draft) void lookup();
                else cancel();
              };
            } else {
              checking = false;
              pendingField = null;
              status("empty");
            }
            return;
          }
          checking = false;
          pendingField = null;
          if (reply?.status !== "draft" || !Number.isInteger(reply.expires) ||
              Date.now() >= reply.expires * 1000 || !reply.text.startsWith("[CTX_INJECT ") ||
              !reply.text.endsWith(draft)) return stop("ERR");
          if (globalThis.memoryAlreadyShown?.(url, reply.text)) {
            status("seen");
            await send({badge: "SEEN"});
            return;
          }
          writing = true;
          const ok = memoryComposer(url, draft, reply.text, reply.expires, reply.versions);
          writing = false;
          if (!ok) status("skipped");
          await send({badge: ok ? "ADD" : "SKIP"});
        } catch {
          if (current === revision) stop("ERR");
        } finally {
          writing = inFlight = false;
          inFlightDraft = null;
          inFlightPromise = null;
          const next = nextLookup;
          nextLookup = null;
          if (next) void next();
        }
      }, delay);
    }
  } catch { stop("ERR"); }
};
if (!globalThis.memoryManaged) void globalThis.startMemoryRecall();

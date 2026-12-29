// Runs in the isolated world on the two approved sites. Never follow a
// conversation across URLs with the previous port or an outstanding draft.
(() => {
  if (globalThis.memoryLifecycle) return;
  globalThis.memoryLifecycle = true;
  globalThis.memoryWatchAttached?.();
  let enabled = false, current, identity, timer, locked = false, revision = 0;
  let retryTimer, retryCount = 0, retryTarget = null;
  let pendingPrivate = false, privateBanner, lockHint, lockHintDismissed = false, lockHintMismatch = false, entry, statusTimer;
  let lastRecallState = "idle";
  let zhLocale = (globalThis.navigator?.language || "").toLowerCase().startsWith("zh");
  const tr = (zhText, enText) => zhLocale ? zhText : enText;
  const applyLocale = val => {
    const nextZh = (val === "zh-CN" || val === "en")
      ? val === "zh-CN"
      : (globalThis.navigator?.language || "").toLowerCase().startsWith("zh");
    if (nextZh === zhLocale) return;
    zhLocale = nextZh;
    if (entry?.isConnected) {
      const state = lastRecallState;
      hideEntry();
      showEntry();
      globalThis.memoryRecallStatus?.(state);
    }
    if (privateBanner?.isConnected) {
      hidePrivateBanner();
      showPrivateBanner();
    }
    if (lockHint?.isConnected) {
      hideLockHint();
      showLockHint(lockHintMismatch);
    }
  };
  chrome.storage?.local?.get?.("language").then(s => applyLocale(s?.language)).catch(() => {});
  const gemini = location.hostname === "gemini.google.com";
  let checkProfile = true;
  let strict = false, verified, blocked = false, lastPanel = null;
  const personalLabels = [
    "Personal", "Personal account", "Personal workspace",
    "个人账户", "个人账号", "个人工作区", "个人",
    "個人帳戶", "個人帳號", "個人工作區", "個人"
  ];
  function sessionWorkspaces(account) {
    if (typeof account?.id !== "string" || !account.id.trim()) return [];
    if (account.structure === "personal") return personalLabels;
    // A nameless Edu/team session is ambiguous. A workspace can even be
    // named Personal, so only an explicit personal structure proves that scope.
    const name = typeof account.name === "string" ? account.name.trim() : "";
    return name && !personalLabels.includes(name) ? [name] : [];
  }
  // One discreet control even before typing, and even when recall is empty.
  // The preview temporarily takes its place and offers the same private action.
  const position = () => globalThis.memoryPositionPanel?.(entry || privateBanner || lockHint);
  addEventListener("resize", position);
  function hideEntry() {
    clearTimeout(statusTimer);
    entry?.remove();
    entry = null;
    delete globalThis.memoryRecallStatus;
  }
  function showEntry() {
    if (entry?.isConnected) return;
    const url = location.href;
    const chip = document.createElement("div");
    chip.setAttribute("data-memory-private-entry", "");
    chip.style.cssText = "position:fixed;right:16px;top:68px;z-index:2147483645";
    const shadow = chip.attachShadow({mode:"closed"});
    const style = document.createElement("style");
    style.textContent = `:host{color-scheme:light dark}
      div{display:flex;align-items:center;gap:8px;max-width:84vw;border-radius:12px;
        background:Canvas;color:CanvasText;border:1px solid #87999970;padding:2px 6px 2px 12px;
        font:12px/1.4 system-ui;box-shadow:0 2px 8px #0001}
      span{opacity:.8}button{font:inherit;color:inherit;white-space:nowrap;background:none;
        border:0;border-radius:8px;cursor:pointer;padding:6px}
      button:hover{background:#87999925}`;
    const box = document.createElement("div"), status = document.createElement("span");
    status.setAttribute("role","status");
    const button = document.createElement("button");
    button.textContent = tr("开启私聊", "Private chat");
    button.title = tr("此会话中 Memory 不再保存或引用内容", "Stop saving and recalling with Memory in this chat");
    button.setAttribute("aria-label", button.title);
    button.onclick = e => {
      if (e.isTrusted && chip.isConnected && location.href === url && globalThis.memoryAccount?.())
        void globalThis.memorySetPrivateChat(true);
    };
    box.append(status, button);
    shadow.append(style, box);
    (document.body || document.documentElement)?.append(chip);
    entry = chip;
    globalThis.memoryRecallStatus = (state, detail) => {
      lastRecallState = state || "idle";
      clearTimeout(statusTimer);
      chip.hidden = state === "preview";
      const label = {
        checking:tr("查找中 · 现在发送不附带", "Searching · Send now without memory"),
        attaching:tr("正在附带相关记忆…", "Attaching memory…"),
        attached:(detail && globalThis.memoryDescribePacket?.(detail, zhLocale)) || tr("已自动附带相关记忆", "Memory attached"),
        empty:tr("没有相关记忆", "No related memory"),
        seen:tr("本段已附过 · 不重复", "Already shared in this chat"),
        skipped:tr("本次不附带记忆", "No memory attached"),
        late:tr("查找未完成 · 本次不附带", "Still searching · No memory attached"),
        error:tr("查找不可用 · 不附带记忆", "Recall unavailable · No memory attached")
      }[state];
      status.textContent = label || "Memory";
      if (label && state !== "checking" && state !== "attaching" && state !== "error")
        statusTimer = setTimeout(() => { status.textContent = "Memory"; }, state === "attached" ? 3200 : 2600);
      if (!chip.hidden) position();
    };
    globalThis.memoryRecallStatus("idle");
  }
  function clearRetry() {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
  function hideLockHint() {
    lockHint?.remove();
    lockHint = null;
  }
  function showLockHint(mismatch) {
    if (gemini || !strict || lockHintDismissed || lockHint?.isConnected) return;
    lockHintMismatch = Boolean(mismatch);
    const chip = document.createElement("div");
    chip.setAttribute("data-memory-lock-hint", "");
    chip.style.cssText = "position:fixed;right:16px;top:68px;z-index:2147483645";
    const shadow = chip.attachShadow({mode:"closed"});
    const style = document.createElement("style");
    style.textContent = ":host{color-scheme:light dark}div{display:flex;align-items:center;gap:8px;background:Canvas;color:CanvasText;border:1px solid #87999970;border-radius:12px;padding:6px 10px;font:12px/1.4 system-ui;box-shadow:0 2px 10px #0001}button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;padding:0 4px;opacity:.75}";
    const box = document.createElement("div");
    const label = document.createElement("span");
    label.textContent = mismatch ?
      tr("Memory 已暂停 · 请切换到已绑定的账号和工作区",
        "Memory paused · Switch to your linked account and workspace") :
      tr("Memory 已暂停 · 点击左下角头像，再将鼠标移到姓名上，展开邮箱和工作区",
        "Memory paused · Open your profile at bottom left, then hover over your name to show your email and workspace");
    label.style.cssText = "max-width:min(310px,74vw)";
    const closeBtn = document.createElement("button");
    closeBtn.textContent = "×";
    closeBtn.setAttribute("aria-label", tr("关闭提示", "Dismiss hint"));
    closeBtn.onclick = () => { lockHintDismissed = true; hideLockHint(); };
    box.append(label, closeBtn);
    shadow.append(style, box);
    (document.body || document.documentElement)?.append(chip);
    lockHint = chip;
    position();
  }
  // A separate flag for each thread avoids lost updates from other tabs and
  // never silently expires older private chats. Continue honoring legacy lists.
  async function chatPrivateKey(targetUrl) {
    const parsed = new URL(targetUrl);
    const path = gemini
      ? parsed.pathname.replace(/^\/(?:u\/\d+\/)?(?:app|gem\/[\w-]+)\/([\w-]+)$/, "/app/$1")
      : parsed.pathname.replace(/^\/g\/[\w-]+\/c\/([\w-]+)$/, "/c/$1");
    if (!/^\/(?:c|app)\/[\w-]+$/.test(path)) return null;
    return memoryDigest("private:" + parsed.origin + path);
  }
  async function savedPrivate(key) {
    const flag = "privateChat:" + key;
    const data = await chrome.storage.local.get([flag, "privateChats"]);
    if (typeof data[flag] === "boolean") return data[flag];
    if (data[flag] !== undefined) throw Error("Unreadable private chat flag");
    if (data.privateChats === undefined) return false;
    if (!Array.isArray(data.privateChats)) throw Error("Unreadable private chat flags");
    return data.privateChats.includes(key);
  }
  let settingPrivate = false, privateWriteFailed = false;
  function hidePrivateBanner() {
    privateBanner?.remove();
    privateBanner = null;
  }
  function showPrivateBanner() {
    if (privateBanner?.isConnected) return;
    const chip = document.createElement("div");
    chip.setAttribute("data-memory-private", "");
    chip.style.cssText = "position:fixed;right:16px;top:68px;z-index:2147483645";
    const shadow = chip.attachShadow({mode:"closed"});
    const style = document.createElement("style");
    style.textContent = ":host{color-scheme:light dark}div{display:flex;align-items:center;gap:8px;background:Canvas;color:CanvasText;border:1px solid #87999970;border-radius:12px;padding:6px 10px;font:12px/1.4 system-ui;box-shadow:0 2px 10px #0001}button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;text-decoration:underline;padding:0 2px}";
    const box = document.createElement("div");
    const label = document.createElement("span");
    label.textContent = privateWriteFailed ?
      tr("无法记住私聊设置 · 此标签页已暂停，关闭前请重试", "Private setting not saved · Paused in this tab. Retry before closing.") :
      tr("本次私聊 · 不保存、不引用", "Private chat · Not saved or recalled");
    const exit = document.createElement("button");
    exit.textContent = privateWriteFailed ? tr("重试", "Retry") : tr("退出", "Exit");
    exit.onclick = () => {
      if (privateWriteFailed) return void globalThis.memorySetPrivateChat(true);
      if (!pendingPrivate && !confirm(tr("退出私聊会允许 Memory 保存和引用这段会话，包括此前的内容。确定退出？",
        "Exiting private mode allows Memory to save and recall this entire chat, including earlier messages. Continue?"))) return;
      void globalThis.memorySetPrivateChat(false);
    };
    box.append(label, exit);
    shadow.append(style, box);
    (document.body || document.documentElement)?.append(chip);
    privateBanner = chip;
    position();
  }
  function stopAdapters() {
    globalThis.memoryAccount = () => false;
    hideEntry();
    hideLockHint();
    globalThis.stopMemoryRecall?.();
    globalThis.stopMemoryArchive?.();
    globalThis.memoryRestoreDraft?.();
    globalThis.memoryLocalDisplay?.collapse();
    globalThis.clearMemoryPreview?.();
  }
  globalThis.memorySetPrivateChat = async on => {
    if (settingPrivate) return;
    settingPrivate = true;
    revision++;
    stopAdapters();
    globalThis.memoryUploads?.clear();
    const url = location.href;
    try {
      const key = await chatPrivateKey(url);
      if (key) await chrome.storage.local.set({["privateChat:" + key]: on});
      pendingPrivate = on && !key;
      privateWriteFailed = false;
    } catch {
      privateWriteFailed = true;
    }
    settingPrivate = false;
    hidePrivateBanner();
    current = undefined;
    await sync();
  };
  async function isPrivateChat(url) {
    const key = await chatPrivateKey(url);
    if (!key) return pendingPrivate;
    if (!pendingPrivate) return savedPrivate(key);
    // New threads receive their permanent URL after the first message.
    pendingPrivate = false;
    try {
      await chrome.storage.local.set({["privateChat:" + key]: true});
    } catch {
      privateWriteFailed = true;
      throw Error("Failed to save private chat");
    }
    return true;
  }
  function identify(panel) {
    if (gemini) return memoryGeminiIdentity();
    if (!checkProfile) return null;
    if (panel === undefined) panel = memoryChatGPTIdentity();
    if (!strict) return panel;
    if (!panel || verified?.panel !== panel) verified = null;
    const menu = memoryChatGPTMenu();
    if (blocked && menu === null) blocked = false;
    if (blocked || !panel || menu === false) {
      verified = null;
      return null;
    }
    if (menu) {
      const key = JSON.stringify([panel,menu]);
      // Closing an unexpected menu before the native reply must not restore
      // the previous workspace's verified state.
      if (verified?.key !== key) verified = null;
      return key;
    }
    return verified?.key || null;
  }
  function invalidate() {
    if (!strict) return;
    verified = null;
    blocked = true;
    void sync();
  }
  // Recheck other open tabs too when an account or workspace is selected.
  addEventListener("click", e => {
    if (!enabled || !strict || !e.isTrusted || !e.target.closest?.('[role=menuitem]')) return;
    if (memoryChatGPTMenu() === null && !e.target.closest('aside [aria-haspopup=menu]')) return;
    invalidate();
    chrome.storage.local.set({scopeChange:crypto.randomUUID()}).catch(() => {});
  }, true);
  // An account can disappear and return between two timer ticks. Stop the
  // entire session together, even if only one adapter noticed the change.
  const watch = new MutationObserver(records => {
    if (records.some(r => gemini ? r.target.matches?.('a[href^="https://accounts.google.com/"]') :
        (r.target.parentElement?.closest("aside") || r.target.matches?.("aside") ||
         (strict && !r.target.parentElement?.closest("main") && !r.target.matches?.("main"))))) void sync();
  });
  async function sync() {
    const url = enabled ? location.href : "";
    const panel = url && strict ? memoryChatGPTIdentity() : null;
    let email = url ? identify(strict ? panel : undefined) : null;
    // A second switch can invalidate the binding reply before it reports
    // a mismatch. Quarantine the old DOM synchronously on identity loss.
    if (enabled && identity && identity !== email) locked = true;
    // A route/account change can precede the transcript rerender. Do not
    // attribute elements seen under a rejected account to the next account.
    if (locked && enabled) {
      const owners = globalThis.memoryMessageOwners ??= new WeakMap();
      for (const node of document.querySelectorAll(gemini ? "main user-query, main model-response" :
          "main [data-accepted-prompt-id], main [data-message-author-role], main [data-chatgpt-assistant-response]"))
        owners.set(node, null);
    }
    if (settingPrivate || (current === url && identity === email && lastPanel === panel)) return;
    lastPanel = panel;
    const targetKey = url + "\n" + (email ?? "");
    if (retryTarget !== targetKey) {
      clearRetry();
      retryCount = 0;
      retryTarget = targetKey;
    }
    if (!enabled || identity !== email) globalThis.memoryUploads?.clear();
    else globalThis.memoryUploads?.navigate(url);
    const attempt = ++revision;
    stopAdapters();
    current = url;
    identity = email;
    const validUrl = globalThis.memoryCanonicalUrl
      ? !!globalThis.memoryCanonicalUrl(url, true)
      : /^https:\/\/(chatgpt\.com\/(?:c\/[\w-]+|g\/[\w-]+\/(?:project|c\/[\w-]+)|g\/g-[\w-]+)?|gemini\.google\.com\/(?:u\/\d+\/)?(?:app(?:\/[\w-]+)?|gem\/[\w-]+(?:\/[\w-]+)?))$/.test(url);
    if (!validUrl) {
      // A temporary chat can still be rendered when its query string goes
      // away. Keep those message nodes out of the next authorized transcript.
      if (url && new URL(url).searchParams.has("temporary-chat")) locked = true;
      hidePrivateBanner();
      return;
    }
    let privateChat;
    try {
      if (privateWriteFailed) throw Error("Private setting unavailable");
      privateChat = await isPrivateChat(url);
    } catch {
      if (attempt !== revision) return;
      if (privateWriteFailed) {
        hidePrivateBanner();
        showPrivateBanner();
      }
      chrome.runtime.sendMessage({url, auto:true, continuous:true, badge:"ERR"}).catch(() => {});
      return;
    }
    if (attempt !== revision || location.href !== url) return;
    if (privateChat) {
      locked = true;
      globalThis.memoryUploads?.clear();
      hideLockHint();
      showPrivateBanner();
      chrome.runtime.sendMessage({url, auto:true, continuous:true, badge:"PRIV"}).catch(() => {});
      return;
    }
    hidePrivateBanner();
    let digest = null;
    {
      const reply = await chrome.runtime.sendMessage({url, continuous:true, binding:true}).catch(() => null);
      if (attempt !== revision) return;
      if (reply?.status !== "binding") {
        chrome.runtime.sendMessage({url, auto:true, continuous:true, badge:"ERR"}).catch(() => {});
        if (enabled && retryCount < 5) {
          const wait = Math.min(30000, 2000 * (2 ** retryCount++));
          clearRetry();
          retryTimer = setTimeout(() => {
            if (enabled && location.href === url && attempt === revision) {
              current = undefined;
              void sync();
            }
          }, wait);
        }
        return;
      }
      retryCount = 0;
      clearRetry();
      digest = gemini ? reply.gemini_digest : reply.chatgpt_digest ?? null;
      if (!digest && reply.require_binding?.includes(gemini ? "gemini" : "chatgpt")) {
        verified = null;
        chrome.runtime.sendMessage({url, auto:true, continuous:true, badge:"LOCK"}).catch(() => {});
        return;
      }
      if (!gemini && digest?.startsWith("scope:") && !strict) {
        strict = true;
        identity = null;
        current = undefined;
        return sync();
      }
      if (!gemini && !digest) {
        checkProfile = false;
        identity = null;
      }
      // Seamless strict-lock verification: if the visible sidebar avatar is
      // present and the same-origin session proves the exact cryptographic
      // (panel, email, workspace) hash, unlock automatically without manual hover.
      if (!gemini && strict && !email && !blocked && digest?.startsWith("scope:") && typeof fetch === "function") {
        if (panel && memoryChatGPTMenu() === null) {
          try {
            const sessRes = await fetch("/api/auth/session", {credentials: "include"});
            if (attempt !== revision) return;
            if (sessRes?.ok) {
              const sess = await sessRes.json().catch(() => null);
              const sessEmail = typeof sess?.user?.email === "string" ? sess.user.email.trim().toLowerCase() : "";
              const account = sess?.account;
              if (sessEmail) {
                for (const ws of sessionWorkspaces(account)) {
                  const candKey = JSON.stringify([panel, JSON.stringify([sessEmail, ws])]);
                  if ("scope:" + await memoryDigest(candKey) === digest) {
                    if (attempt !== revision || memoryChatGPTIdentity() !== panel) return;
                    email = candKey;
                    verified = {panel, key: candKey};
                    identity = email;
                    break;
                  }
                }
              }
            }
          } catch {}
        }
      }
      if (digest === null ? new URL(url).pathname.startsWith("/u/") :
          !email || (strict ? "scope:" : "") + await memoryDigest(email) !== digest) {
        if (attempt === revision) {
          if (strict) {
            verified = null;
            showLockHint(Boolean(email));
          }
          locked = locked || Boolean(email || globalThis.memoryMessageOwners ||
            document.querySelector("sidenav-mavatar-footer a[gem-open-account-menu][aria-label]"));
          chrome.runtime.sendMessage({url, auto:true, continuous:true, badge:"LOCK"}).catch(() => {});
        }
        return;
      }
    }
    if (attempt !== revision || location.href !== url || (digest && identify() !== email)) return;
    hideLockHint();
    lockHintDismissed = false;
    if (strict) verified = {panel:memoryChatGPTIdentity(),key:email};
    locked = false;
    globalThis.memoryAccount = () => attempt === revision && location.href === url &&
      (!digest || identify() === email) ? {digest} : false;
    showEntry();
    globalThis.startMemoryRecall(true);
    globalThis.startMemoryArchive(true);
    if (!gemini && digest?.startsWith("scope:")) scheduleChatGPTSync(false);
  }
  let chatgptSyncing = false, chatgptSyncTimer = null;
  function scheduleChatGPTSync(force) {
    clearTimeout(chatgptSyncTimer);
    if (gemini || chatgptSyncing) return;
    chatgptSyncTimer = setTimeout(() => { void runChatGPTSync(force); }, force ? 50 : 3500);
  }
  function sameWorkspace(session, key) {
    // The browser's active API session can change while an old tab still
    // displays a verified profile. Never infer workspace ownership from the
    // avatar, account email alone, or an unrelated menu entry.
    const [email, workspace] = JSON.parse(JSON.parse(key)[1]);
    const account = session?.account;
    return typeof session?.user?.email === "string" &&
      session.user.email.trim().toLowerCase() === email && sessionWorkspaces(account).includes(workspace);
  }
  function excluded(item, accountId) {
    return item?.is_temporary || item?.is_temporary_chat || item?.is_private ||
      (item?.account_id && item.account_id !== accountId);
  }
  async function skipHistory(item, cid, accountId) {
    if (excluded(item, accountId)) return true;
    const key = await chatPrivateKey("https://chatgpt.com/c/" + cid);
    return !key || await savedPrivate(key);
  }
  async function runChatGPTSync(force = false) {
    if (gemini || chatgptSyncing || !enabled) return {status:"idle", synced:0, skipped:0};
    const proof = globalThis.memoryAccount?.();
    if (!strict || !verified || !proof?.digest?.startsWith("scope:"))
      return {status:"locked", synced:0, skipped:0};
    const attempt = revision, url = location.href;
    const active = () => enabled && revision === attempt && location.href === url &&
      globalThis.memoryAccount?.()?.digest === proof.digest;
    if (!force) {
      const prev = await chrome.storage.local.get("chatgptLastAutoSync").catch(() => ({}));
      if (prev.chatgptLastAutoSync && Date.now() - prev.chatgptLastAutoSync < 30 * 60 * 1000)
        return {status:"recent", synced:0, skipped:0};
    }
    if (!active() || chatgptSyncing) return {status:"stopped", synced:0, skipped:0};
    chatgptSyncing = true;
    let synced = 0, skipped = 0, status = "ok";
    const maxFetch = force ? 150 : 40;
    try {
      const stateReply = await chrome.runtime.sendMessage({
        webSync:"state", continuous:true, url, digest:proof.digest
      }).catch(() => null);
      if (!active() || stateReply?.status !== "sync-state") {
        status = "stopped";
        return {status, synced, skipped};
      }
      const known = stateReply.known || {};
      const missingMeta = new Set(Array.isArray(stateReply.missing_meta) ? stateReply.missing_meta : []);
      const sessRes = await fetch("/api/auth/session", {credentials:"include"});
      if (!sessRes.ok) { status = "limited"; return {status, synced, skipped}; }
      const sess = await sessRes.json().catch(() => null);
      if (!active() || !sameWorkspace(sess, verified.key)) {
        if (active() && sess?.account?.id) invalidate();
        status = "locked";
        return {status, synced, skipped};
      }
      const token = sess?.accessToken;
      if (typeof token !== "string" || !token) { status = "limited"; return {status, synced, skipped}; }
      const headers = {Authorization:`Bearer ${token}`};

      // Sync ChatGPT Project / Custom GPT container names and discover Project conversations.
      const projectMap = new Map();
      const projectConvItems = new Map();
      function rememberProjectChat(item, gid) {
        if (typeof item?.id !== "string" || !/^[\w-]+$/.test(item.id)) return;
        const previous = projectConvItems.get(item.id);
        // The sidebar and project endpoint can disagree after a move. Never
        // guess a project when their IDs disagree, or undo a privacy exclusion.
        if (previous && excluded(previous.item, sess.account.id)) return;
        projectConvItems.set(item.id, {item, gid:previous && previous.gid !== gid ? null : gid});
      }
      try {
        if (active()) {
          const sbRes = await fetch("/backend-api/gizmos/snorlax/sidebar", {credentials:"include", headers});
          if (sbRes?.ok && active()) {
            const sbData = await sbRes.json().catch(() => null);
            const sbItems = !excluded(sbData, sess.account.id) && Array.isArray(sbData?.items) ? sbData.items : [];
            const containers = [];
            const projectIds = [];
            for (const entry of sbItems) {
              const g = entry?.gizmo?.gizmo || entry?.gizmo || entry;
              if ([entry, entry?.gizmo, g].some(item => excluded(item, sess.account.id))) continue;
              const gid = typeof g?.id === "string" && /^[\w-]+$/.test(g.id) ? g.id : null;
              const gname = typeof g?.display?.name === "string" ? g.display.name.trim()
                : (typeof g?.name === "string" ? g.name.trim() : "");
              if (!gid) continue;
              const gtype = (gid.startsWith("g-p-") || g?.gizmo_type === "snorlax") ? "chatgpt_project" : "custom_gpt";
              if (gname) {
                const desc = typeof g?.display?.description === "string" ? g.display.description.trim() : "";
                containers.push({
                  container_id: gid,
                  container_type: gtype,
                  name: gname,
                  ...(desc ? {description: desc} : {})
                });
                projectMap.set(gid, {container_id: gid, container_type: gtype, name: gname});
              }
              if (Array.isArray(entry?.conversations?.items)) {
                for (const ci of entry.conversations.items) rememberProjectChat(ci, gid);
              }
              if (gtype === "chatgpt_project" && projectIds.length < 20) projectIds.push(gid);
            }
            if (containers.length && active()) {
              await chrome.runtime.sendMessage({
                webSync:"containers", continuous:true, url, digest:proof.digest, containers
              }).catch(() => null);
            }
            for (const gid of projectIds) {
              if (!active()) { status = "stopped"; break; }
              try {
                const gRes = await fetch(`/backend-api/gizmos/${encodeURIComponent(gid)}/conversations?cursor=0`,
                  {credentials:"include", headers});
                if (gRes?.ok) {
                  const gData = await gRes.json().catch(() => null);
                  if (!excluded(gData, sess.account.id) && Array.isArray(gData?.items))
                    for (const ci of gData.items) rememberProjectChat(ci, gid);
                }
              } catch {}
            }
          }
        }
      } catch {}
      if (!active()) { status = "stopped"; return {status, synced, skipped}; }

      const seenCids = new Set();
      async function syncConversation(cid, item) {
        if (synced >= maxFetch) { status = "partial"; return "limit"; }
        if (!active()) { status = "stopped"; return "stop"; }
        if (typeof cid !== "string" || !/^[\w-]+$/.test(cid) || seenCids.has(cid)) return "skip";
        // A skipped temporary/private thread must also stay skipped during
        // the later metadata backfill, where its list flags aren't available.
        seenCids.add(cid);
        const projectHint = projectConvItems.get(cid);
        if (excluded(projectHint?.item, sess.account.id) || await skipHistory(item, cid, sess.account.id)) return "skip";
        if (!active()) { status = "stopped"; return "stop"; }
        const rawTs = item?.update_time ?? item?.create_time;
        const itemSec = typeof rawTs === "number" ? rawTs : (typeof rawTs === "string" ? Date.parse(rawTs) / 1000 : 0);
        if (Object.hasOwn(known, cid) && itemSec > 0 && itemSec <= known[cid] && !missingMeta.has(cid)) {
          skipped++;
          return "unchanged";
        }
        const detailRes = await fetch(`/backend-api/conversation/${encodeURIComponent(cid)}`,
          {credentials:"include", headers});
        if (!detailRes.ok) { status = "limited"; return "error"; }
        const chat = await detailRes.json().catch(() => null);
        if (!chat?.mapping || typeof chat.mapping !== "object") { status = "limited"; return "error"; }
        if ((chat.id && chat.id !== cid) || (chat.conversation_id && chat.conversation_id !== cid) ||
            await skipHistory(chat, cid, sess.account.id)) return "skip";
        if (!active()) { status = "stopped"; return "stop"; }
        if (!chat.id && !chat.conversation_id) chat.id = cid;
        const gid = chat.gizmo_id || item?.gizmo_id || projectHint?.gid;
        if (gid && !chat.gizmo_id) chat.gizmo_id = gid;
        const gname = gid && projectMap.get(gid)?.name;
        if (gname && !chat.gizmo_name) chat.gizmo_name = gname;
        const saveReply = await chrome.runtime.sendMessage({
          webSync:"chat", continuous:true, url, digest:proof.digest, chat
        }).catch(() => null);
        if (saveReply?.status !== "synced") { status = "stopped"; return "stop"; }
        missingMeta.delete(cid);
        synced++;
        if (itemSec > 0) known[cid] = itemSec;
        await new Promise(r => setTimeout(r, 350));
        return "synced";
      }

      let offset = 0;
      const limit = 28;
      let total = null;
      let unchangedPages = 0;
      while (synced < maxFetch && (total === null || offset < total)) {
        if (!active()) { status = "stopped"; break; }
        const listRes = await fetch(`/backend-api/conversations?offset=${offset}&limit=${limit}&order=updated`,
          {credentials:"include", headers});
        if (!listRes.ok) { status = "limited"; break; }
        const listData = await listRes.json().catch(() => null);
        const items = Array.isArray(listData?.items) ? listData.items : null;
        if (!items || excluded(listData, sess.account.id)) { status = "limited"; break; }
        if (typeof listData.total === "number") total = listData.total;
        if (!items.length) break;
        let pageChanged = 0;
        for (const item of items) {
          const cid = item?.id;
          const outcome = await syncConversation(cid, item);
          if (outcome === "synced") pageChanged++;
          else if (outcome === "limit" || outcome === "stop" || outcome === "error") break;
        }
        if (status !== "ok") break;
        if (pageChanged === 0 && !force) {
          unchangedPages++;
          if (unchangedPages >= 2) break;
        } else {
          unchangedPages = 0;
        }
        offset += items.length;
        if (synced >= maxFetch && (total !== null ? offset < total : items.length === limit)) {
          status = "partial";
          break;
        }
        if (items.length < limit) break;
        await new Promise(r => setTimeout(r, 250));
      }
      if (status === "ok") {
        for (const {item} of projectConvItems.values()) {
          const cid = item?.id;
          if (!cid || seenCids.has(cid)) continue;
          const outcome = await syncConversation(cid, item);
          if (outcome === "limit" || outcome === "stop" || outcome === "error") break;
        }
      }
      if (status === "ok" && missingMeta.size) {
        for (const cid of [...missingMeta]) {
          if (seenCids.has(cid)) continue;
          const outcome = await syncConversation(cid, {id: cid});
          if (outcome === "limit" || outcome === "stop" || outcome === "error") break;
        }
      }
      return {status, synced, skipped};
    } catch {
      status = "limited";
      return {status, synced, skipped};
    } finally {
      chatgptSyncing = false;
      const now = Date.now();
      chrome.storage.local.set({
        ...(status === "ok" && {chatgptLastAutoSync: now}),
        chatgptSyncStatus: {status, synced, skipped, at: new Date(now).toISOString()}
      }).catch(() => {});
    }
  }
  chrome.runtime?.onMessage?.addListener?.((msg, _sender, respond) => {
    if (msg?.memorySyncChatGPT === true && !gemini) {
      runChatGPTSync(true).then(respond).catch(() => respond({status:"limited", synced:0, skipped:0}));
      return true;
    }
  });
  function setEnabled(on) {
    enabled = on === true;
    clearRetry();
    clearTimeout(chatgptSyncTimer);
    retryCount = 0;
    retryTarget = null;
    if (!enabled) {
      verified = null;
      hidePrivateBanner();
      hideLockHint();
    }
    clearInterval(timer);
    watch.disconnect();
    if (enabled) {
      checkProfile = true;
      watch.observe(document, {subtree:true, attributes:true, attributeFilter:["aria-label","hidden","src","aria-current","aria-expanded","aria-controls"],
        childList:!gemini,characterData:!gemini});
      timer = setInterval(sync, 500);
    }
    void sync();
  }
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (changes.language) applyLocale(changes.language.newValue);
    if (changes.scopeChange) invalidate();
    if (changes.memoryBindingChange) {
      verified = null;
      strict = false;
      checkProfile = true;
      current = undefined;
      globalThis.memoryUploads?.clear();
    }
    if (changes.continuous) {
      setEnabled(changes.continuous.newValue);
    } else if (changes.memoryBindingChange || changes.privateChats ||
               Object.keys(changes).some(k => k.startsWith("privateChat:"))) {
      current = undefined;
      void sync();
    }
  });
  chrome.storage.local.get("continuous").then(data => {
    setEnabled(data.continuous);
  }).catch(() => {
    setEnabled(false);
    chrome.runtime.sendMessage({url:location.href, auto:true, continuous:true, badge:"ERR"}).catch(() => {});
  });
  navigation.addEventListener("currententrychange", sync);
  addEventListener("pagehide", () => { verified = null; revision++; current = undefined; });
  addEventListener("pageshow", sync);
})();

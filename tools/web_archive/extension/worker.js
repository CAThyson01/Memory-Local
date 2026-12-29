const sessions = new Map();
const destination = /^https:\/\/(chatgpt\.com\/(c\/[\w-]+|g\/[\w-]+\/(?:project|c\/[\w-]+)|g\/g-[\w-]+)?|gemini\.google\.com\/(u\/\d+\/)?(?:app(\/[\w-]+)?|gem\/[\w-]+(\/[\w-]+)?))$/;
const conversationUrl = /^https:\/\/(chatgpt\.com\/(?:g\/[\w-]+\/)?c\/[\w-]+|gemini\.google\.com\/(?:u\/\d+\/)?(?:app\/[\w-]+|gem\/[\w-]+\/[\w-]+))$/;
function canonicalUrl(raw, continuous = false) {
  if (typeof raw !== "string") return null;
  if (destination.test(raw)) return raw;
  if (!continuous) return null;
  try {
    const u = new URL(raw);
    if (u.protocol !== "https:" || u.username || u.password || u.hash) return null;
    const base = u.origin + u.pathname;
    if (!destination.test(base)) return null;
    const gemini = u.origin === "https://gemini.google.com";
    const allowed = gemini ? new Set(["pageId", "hl", "pli", "authuser"]) : new Set(["model", "hints", "oai-dm", "src"]);
    for (const key of u.searchParams.keys()) {
      if (!allowed.has(key)) return null;
    }
    return base;
  } catch {
    return null;
  }
}
const proofKey = url => url.startsWith("https://chatgpt.com/") ? "chatgpt_digest" : "gemini_digest";
async function accountProof(tabId, documentId, url) {
  if (!documentId) return false;
  const [result] = await chrome.scripting.executeScript({
    target: {tabId, documentIds:[documentId]}, args:[url],
    func: expected => location.href === expected && globalThis.memoryAccount?.() || false
  });
  return result?.result;
}
// Chrome keeps sender.url at the initial document URL after pushState.
// For a managed SPA, verify the current URL inside that exact document.
async function currentDocument(sender) {
  if (sender.url === sender.tab.url) return true;
  if (!sender.documentId || !canonicalUrl(sender.url, true) ||
      new URL(sender.url).origin !== new URL(sender.tab.url).origin) return false;
  const [frame] = await chrome.scripting.executeScript({
    target: {tabId: sender.tab.id, documentIds: [sender.documentId]},
    func: () => window === top ? location.href : null
  });
  return frame?.result === sender.tab.url;
}
chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  const {tab, frameId} = sender;
  const url = tab?.url;
  const cleanUrl = canonicalUrl(url, msg.continuous === true);
  if (!tab || tab.incognito || frameId !== 0 || (sender.url !== url && msg.continuous !== true) ||
      !cleanUrl || msg.url !== url) return;
  if (msg.binding === true && msg.continuous === true) {
    sendRecall({op:"binding"}, sender).then(respond).catch(() => respond(null));
    return true;
  }
  if ((msg.webSync === "state" || msg.webSync === "chat" || msg.webSync === "containers") &&
      msg.continuous === true && cleanUrl.startsWith("https://chatgpt.com/")) {
    (async () => {
      if (!await currentDocument(sender) || !(await chrome.storage.local.get("continuous")).continuous)
        return {status:"stopped"};
      const proof = await accountProof(tab.id, sender.documentId, url);
      if (!proof?.digest?.startsWith("scope:") || proof.digest !== msg.digest) return {status:"stopped"};
      const request = msg.webSync === "state"
        ? {op:"web-sync-state", url:cleanUrl, continuous:true, chatgpt_digest:proof.digest}
        : msg.webSync === "containers"
          ? {op:"web-sync-containers", url:cleanUrl, continuous:true, chatgpt_digest:proof.digest, containers:msg.containers}
          : {op:"web-sync-chat", url:cleanUrl, continuous:true, chatgpt_digest:proof.digest, chat:msg.chat};
      return chrome.runtime.sendNativeMessage("org.memory.archive", request);
    })().then(respond).catch(() => respond({status:"stopped"}));
    return true;
  }
  if (msg.warm === true && msg.continuous === true) {
    const request = {url:cleanUrl, continuous:true, warm:true};
    if (msg.digest) request[proofKey(cleanUrl)] = msg.digest;
    draftRecall(request, sender).then(respond).catch(() => respond(null));
    return true;
  }
  if (msg.auto !== true) return;
  if (msg.badge) {
    if (["OFF", "ADD", "SKIP", "SEEN", "ERR", "LOCK", "PRIV"].includes(msg.badge)) badge(tab.id, msg.badge);
    respond(null);
    return;
  }
  const request = {url:cleanUrl, auto: true};
  if (typeof msg.draft === "string") request.draft = msg.draft;
  badge(tab.id, "…");
  if (msg.continuous === true) request.continuous = true;
  if (msg.digest) request[proofKey(cleanUrl)] = msg.digest;
  sendRecall(request, sender).then(reply => {
    badge(tab.id, {armed:"AUTO", empty:"NONE", draft:"…"}[reply.status] || "ERR");
    respond(reply);
  }).catch(() => { badge(tab.id, "ERR"); respond(null); });
  return true;
});
// A native messaging port owns the local model pair. Serialize replies and
// recheck the originating document after waiting for a different tab's query.
let recallPort, idleTimer, cancelDraft, queue = Promise.resolve(), generation = 0;
function releaseRecall() {
  clearTimeout(idleTimer);
  const port = recallPort;
  recallPort = null;
  cancelDraft?.();
  port?.disconnect();
}
function draftRecall(request, sender) {
  const epoch = generation;
  const needProof = !!(request.warm || sender.documentId || request.chatgpt_digest || request.gemini_digest);
  const expectedDigest = request[proofKey(request.url)] || null;
  async function proofValid() {
    if (!needProof) return true;
    const proof = await accountProof(sender.tab.id, sender.documentId, sender.tab.url).catch(() => false);
    return !!proof && (proof.digest || null) === expectedDigest;
  }
  const job = queue.then(async () => {
    if (epoch !== generation || !await currentDocument(sender) ||
        !(await chrome.storage.local.get("continuous")).continuous || epoch !== generation)
      return {status:"stopped"};
    if (!await proofValid() || epoch !== generation)
      return {status:"stopped"};
    clearTimeout(idleTimer);
    if (!recallPort) {
      const opened = chrome.runtime.connectNative("org.memory.archive");
      opened.onDisconnect.addListener(() => {
        void chrome.runtime.lastError;
        if (recallPort === opened) recallPort = null;
      });
      recallPort = opened;
    }
    const port = recallPort;
    return new Promise(resolve => {
      function finish(reply) {
        cancelDraft = null;
        clearTimeout(deadline);
        port.onMessage.removeListener(finish);
        port.onDisconnect.removeListener(fail);
        if (recallPort === port) idleTimer = setTimeout(releaseRecall, 300000);
        if (epoch !== generation) return resolve({status:"stopped"});
        if (!needProof || reply?.status !== "draft") return resolve(reply);
        proofValid().then(ok => resolve(ok && epoch === generation ? reply : {status:"stopped"}),
          () => resolve({status:"stopped"}));
      }
      function fail() { finish({status:"stopped"}); }
      cancelDraft = fail;
      const deadline = setTimeout(releaseRecall, 15000);
      port.onMessage.addListener(finish);
      port.onDisconnect.addListener(fail);
      try { port.postMessage(request); }
      catch { releaseRecall(); }
    });
  });
  queue = job.then(() => {}, () => {});
  return job;
}
async function sendRecall(request, sender) {
  if (request.continuous && typeof request.draft === "string") return draftRecall(request,sender);
  if ((request.continuous || request.op === "binding") && (!await currentDocument(sender) ||
      !(await chrome.storage.local.get("continuous")).continuous))
    return {status:"stopped"};
  return chrome.runtime.sendNativeMessage("org.memory.archive", request);
}
chrome.permissions.onRemoved.addListener(({origins}) => {
  if (origins?.length) chrome.storage.local.set({continuous:false});
});
async function attach(tab) {
  if (!tab || tab.incognito || !canonicalUrl(tab.url, true)) return;
  if (!await chrome.permissions.contains({origins:[new URL(tab.url).origin + "/*"]})) return;
  if (!(await chrome.storage.local.get("continuous")).continuous) return;
  try {
    await chrome.scripting.executeScript({target: {tabId: tab.id}, injectImmediately: true,
      files: ["managed.js", "composer.js", "auto.js", "rich.js", "observe.js", "uploads.js", "continuous.js"]});
  } catch {
    badge(tab.id, "ERR");
  }
}
async function restore() {
  const state = await chrome.storage.local.get(["continuous", "instantSend"]);
  if (state.continuous === false) return;
  const url = [];
  for (const site of chrome.runtime.getManifest().optional_host_permissions) {
    if (await chrome.permissions.contains({origins:[site]})) url.push(site);
  }
  if (!url.length) {
    if (state.continuous === true) await chrome.storage.local.set({continuous: false});
    return;
  }
  if (state.continuous === undefined) {
    const binding = await chrome.runtime.sendNativeMessage("org.memory.archive", {op:"binding"}).catch(() => null);
    if (binding?.status !== "binding" ||
        (await chrome.storage.local.get("continuous")).continuous !== undefined) return;
    await chrome.storage.local.set({continuous: true, ...(state.instantSend === undefined ? {instantSend: true} : {})});
  } else if (state.continuous === true && state.instantSend === undefined) {
    await chrome.storage.local.set({instantSend: true});
  }
  for (const tab of await chrome.tabs.query({url})) void attach(tab);
}
chrome.runtime.onStartup.addListener(restore);
chrome.runtime.onInstalled.addListener(restore);
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && (changes.continuous?.newValue === true || changes.memoryBindingChange)) void restore();
  if (area === "local" && (changes.scopeChange || changes.memoryBindingChange)) {
    generation++;
    releaseRecall();
  }
  if (area === "local" && changes.continuous?.newValue === false) {
    generation++;
    releaseRecall();
    for (const stop of sessions.values()) if (stop.continuous) stop("OFF");
  }
});
chrome.commands.onCommand.addListener(async (command, tab) => {
  if (!["recall-draft", "toggle-auto"].includes(command) || !tab) return;
  const {id: tabId, url} = tab;
  if (tab.incognito || !canonicalUrl(url, true))
    return badge(tabId, "NO");
  try {
    const {continuous} = await chrome.storage.local.get("continuous");
    if (continuous === false || (continuous && command === "toggle-auto"))
      return chrome.runtime.openOptionsPage();
    const cleanUrl = canonicalUrl(url, !!continuous);
    if (!cleanUrl) return badge(tabId, "NO");
    badge(tabId, "…");
    const [installed] = await chrome.scripting.executeScript({target: {tabId}, files: ["composer.js"]});
    if (!installed.documentId) throw Error();
    const target = {tabId, documentIds: [installed.documentId]};
    if (command === "toggle-auto") {
      await chrome.scripting.executeScript({target, files: ["auto.js"]});
      return;
    }
    async function access(expected, combined, expires, versions = null) {
      const [out] = await chrome.scripting.executeScript({target, args: [url, expected, combined, expires, versions],
        func: (url, expected, combined, expires, versions) => {
          if (Date.now() >= expires * 1000 || document.visibilityState !== "visible") return null;
          return globalThis.memoryComposer(url, expected, combined, expires, versions);
        }});
      return out.result;
    }
    const request = {url: cleanUrl};
    const epoch = generation;
    if (continuous) {
      const proof = await accountProof(tabId, installed.documentId, url);
      if (!proof) return badge(tabId, "LOCK");
      if (proof.digest) request[proofKey(cleanUrl)] = proof.digest;
    }
    const draft = await access(null, null, Math.floor(Date.now()/1000) + 10);
    if (!draft || draft.toLowerCase().includes("[ctx_inject")) return badge(tabId, "NO");
    if (epoch !== generation) return badge(tabId, "LOCK");
    const reply = await chrome.runtime.sendNativeMessage("org.memory.archive", {...request, draft});
    if (reply.status === "empty") return badge(tabId, "NONE");
    if (reply.status !== "draft" || !Number.isInteger(reply.expires) ||
        !reply.text.startsWith("[CTX_INJECT ") || !reply.text.endsWith(draft)) throw Error();
    if (continuous) {
      const proof = await accountProof(tabId, installed.documentId, url);
      if (epoch !== generation || !proof || (proof.digest || null) !== (request[proofKey(cleanUrl)] || null))
        return badge(tabId, "LOCK");
    }
    badge(tabId, await access(draft, reply.text, reply.expires, reply.versions) ? "ADD" : "SKIP");
  } catch {
    badge(tabId, "ERR");
  }
});
function badge(tabId, text) {
  chrome.action.setBadgeText({tabId, text}).catch(() => {});
}
chrome.action.onClicked.addListener(async tab => {
  if (!tab) return;
  if (tab.incognito) return badge(tab.id, "NO");
  if ((await chrome.storage.local.get("continuous")).continuous !== undefined)
    return chrome.runtime.openOptionsPage();
  if (sessions.has(tab.id)) return sessions.get(tab.id)("");
  const binding = await chrome.runtime.sendNativeMessage("org.memory.archive", {op:"binding"})
    .catch(() => null);
  if (binding?.status === "binding") return chrome.runtime.openOptionsPage();
  if (!/^https:\/\/(chatgpt\.com\/(?:g\/[\w-]+\/)?c|gemini\.google\.com\/(?:app|gem\/[\w-]+))\/[\w-]+$/.test(tab.url))
    return badge(tab.id, "NO");
  try {
    await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["rich.js", "observe.js"]});
  } catch {
    badge(tab.id, "ERR");
  }
});

function monitorPreview(page, url, cleanUrl) {
  let host, timer, closed = false;
  function stop() {
    if (closed) return;
    closed = true;
    clearTimeout(timer);
    host?.disconnect();
    page.disconnect();
  }
  page.onDisconnect.addListener(stop);
  page.onMessage.addListener(async data => {
    if (host || data.url !== url) return stop();
    try {
      const {continuous} = await chrome.storage.local.get("continuous");
      if (continuous === false || (!continuous && page.sender.url !== url) || !await currentDocument(page.sender))
        return stop();
      if (closed || host) return stop();
      host = chrome.runtime.connectNative("org.memory.archive");
      host.onDisconnect.addListener(() => { void chrome.runtime.lastError; stop(); });
      host.onMessage.addListener(reply => {
        if (closed || reply.status !== "current") return stop();
        page.postMessage({status:"current"});
        timer = setTimeout(() => host.postMessage({op:"check"}), 750);
      });
      const request = {url: cleanUrl, versions: data.versions};
      if (continuous) {
        const proof = await accountProof(page.sender.tab.id, page.sender.documentId, url);
        if (!proof) return stop();
        if (proof.digest) request[proofKey(cleanUrl)] = proof.digest;
      }
      if (!closed) host.postMessage(request);
    } catch { stop(); }
  });
}

chrome.runtime.onConnect.addListener(async page => {
  const {tab, frameId} = page.sender;
  const url = tab?.url;
  const previewUrl = canonicalUrl(url, true);
  if (page.name === "memory-preview" && frameId === 0 && tab && !tab.incognito && previewUrl)
    return monitorPreview(page, url, previewUrl);
  const continuous = page.name === "continuous-archive";
  const cleanUrl = canonicalUrl(url, continuous);
  if ((!continuous && page.name !== "web-archive") || frameId !== 0 || !tab || tab.incognito ||
      (!continuous && page.sender.url !== url) || !cleanUrl ||
      !conversationUrl.test(cleanUrl))
    return page.disconnect();
  if (continuous && !await currentDocument(page.sender).catch(() => false)) return page.disconnect();
  const previous = sessions.get(tab.id);
  if (previous && continuous && previous.url !== url) previous("");
  if (sessions.has(tab.id)) return page.disconnect();
  const host = chrome.runtime.connectNative("org.memory.archive");
  let archiveProof;
  function stop(label = "ERR") {
    if (sessions.get(tab.id) !== stop) return;
    sessions.delete(tab.id);
    page.disconnect();
    host.disconnect();
    badge(tab.id, label);
  }
  Object.assign(stop, {continuous, url});
  sessions.set(tab.id, stop);
  badge(tab.id, "…");
  host.onDisconnect.addListener(() => { void chrome.runtime.lastError; stop(); });
  page.onDisconnect.addListener(() => stop(""));
  host.onMessage.addListener(reply => {
    if (sessions.get(tab.id) !== stop) return;
    if (reply.status === "stopped") {
      const labels = {short: "OLD", conflict: "DIFF", missing: "BASE"};
      return stop(Object.hasOwn(labels, reply.reason) ? labels[reply.reason] : "ERR");
    }
    if (!["ready", "saved"].includes(reply.status)) return stop();
    badge(tab.id, reply.status === "ready" ? "ON" : reply.revoked ? "SKIP" : "OK");
    page.postMessage(reply);
  });
  page.onMessage.addListener(async data => {
    if (sessions.get(tab.id) !== stop) return;
    if (data.url !== url) return stop();
    if (data.status === "waiting") return badge(tab.id, "WAIT");
    if (continuous) {
      const proof = await accountProof(tab.id, page.sender.documentId, url).catch(() => false);
      if (sessions.get(tab.id) !== stop) return;
      if (!proof || !archiveProof || proof.digest !== archiveProof.digest) return stop("LOCK");
    }
    badge(tab.id, "…");
    host.postMessage(cleanUrl !== url ? {...data, url: cleanUrl} : data);
  });
  if (continuous) {
    chrome.storage.local.get("continuous").then(async data => {
      if (sessions.get(tab.id) !== stop) return;
      if (!data.continuous) return stop("OFF");
      const request = {url: cleanUrl, continuous:true};
      {
        const proof = await accountProof(tab.id, page.sender.documentId, url);
        if (!proof) return stop("LOCK");
        archiveProof = proof;
        if (proof.digest) request[proofKey(cleanUrl)] = proof.digest;
      }
      if (sessions.get(tab.id) === stop) host.postMessage(request);
    }).catch(() => stop());
  } else host.postMessage({url});
});
chrome.tabs.onUpdated.addListener((id, change, tab) => {
  const stop = sessions.get(id);
  // ChatGPT can report a second loading event for the same live SPA
  // document. A real unload disconnects the document's port independently.
  const samePage = stop?.continuous && tab?.url === stop.url;
  if ((change.status === "loading" && !samePage) || (change.url && change.url !== stop?.url)) stop?.("");
  // An editor can become usable long before every resource has loaded.
  if (change.url || change.status === "complete") void attach(tab);
});

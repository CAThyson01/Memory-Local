const $ = id => document.getElementById(id);
const language = $("language");
const preference = localStorage.getItem("memory.ui.language");
language.value = ["en", "zh-CN"].includes(preference) ? preference : "auto";
const locale = language.value === "auto" ?
  (/^zh(-|$)/i.test(navigator.language) ? "zh-CN" : "en") : language.value;
const ui = (zh, en) => locale === "en" ? en : zh;
document.documentElement.lang = locale;
// Translate only static interface elements before rendering any user content.
if (locale === "en") {
  for (const el of document.querySelectorAll("[data-en]")) el.textContent = el.dataset.en;
  for (const attr of ["aria-label", "placeholder", "title"]) {
    const key = "data-en-" + attr;
    for (const el of document.querySelectorAll("[" + key + "]")) el.setAttribute(attr, el.getAttribute(key));
  }
}
const syncLanguageStorage = val => {
  try {
    const store = chrome.storage?.local;
    if (!store) return;
    if (val === "en" || val === "zh-CN") return store.set?.({language: val})?.catch?.(() => {});
    return store.remove?.("language")?.catch?.(() => {});
  } catch {}
};
syncLanguageStorage(language.value);
language.onchange = async () => {
  localStorage.setItem("memory.ui.language", language.value);
  localStorage.setItem("memory.ui.language.native", language.value);
  await syncLanguageStorage(language.value);
  await manage("setUiLanguage", {language: language.value}).catch(() => {});
  location.reload();
};
const native = event => chrome.runtime.sendNativeMessage("org.memory.archive", event);
const sites = {gemini:"Gemini", chatgpt:"ChatGPT", codex:"Codex", claude:"Claude Code",
  antigravity:"Antigravity", opencode:"OpenCode"};
const paths = {
  logo:"M6 6H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2M8 2h12q2 0 2 2v12q0 2-2 2H8q-2 0-2-2V4q0-2 2-2M10 7h8M10 11h5",
  panel:"M4 3h16q2 0 2 2v14q0 2-2 2H4q-2 0-2-2V5q0-2 2-2M9 3v18",
  layers:"M2 8l10-6 10 6-10 6zM2 12l10 6 10-6M2 16l10 6 10-6",
  gear:"M9 5l1-3h4l1 3 3 1 3 0 1 4-2 2 2 3-2 3-3 0-2 1-1 3h-4l-1-3-3-1-2 0-2-3 2-3-2-2 1-4h3zM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  plus:"M12 4v16M4 12h16", pause:"M8 5v14M16 5v14",
  search:"M17 17l5 5M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0",
  lock:"M7 10V7a5 5 0 0 1 10 0v3M5 10h14v11H5z",
  refresh:"M20 10a8 8 0 1 0 0 5M20 4v6h-6",
  chat:"M7 18H5a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3h14a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3h-7l-5 4z",
  globe:"M2 12h20M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 2q-8 10 0 20 8-10 0-20",
  screen:"M3 4h18v13H3zM12 17v4M8 21h8", code:"M6 6l-5 6 5 6M18 6l5 6-5 6M15 3l-6 18",
  star:"M12 2Q12 12 2 12Q12 12 12 22Q12 12 22 12Q12 12 12 2Z",
  pen:"M4 16L17 3l4 4L8 20l-5 1zM14 6l4 4",
  trash:"M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15",
  bolt:"M14 2L4 14h7l-1 8 10-12h-7z"
};
function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}
function icon(key, size=19) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", paths[key]);
  svg.append(path);
  for (const [attr, value] of Object.entries({width:size,height:size,viewBox:"0 0 24 24",
    fill:"none",stroke:"currentColor","stroke-width":1.8,"stroke-linecap":"round",
    "stroke-linejoin":"round","aria-hidden":"true"})) svg.setAttribute(attr, value);
  return svg;
}
for (const el of document.querySelectorAll("[data-icon]")) el.append(icon(el.dataset.icon));
function button(label, click, style, symbol) {
  const el = node("button", label, style);
  el.onclick = click;
  if (symbol) el.prepend(icon(symbol));
  return el;
}
function error(message="", retryAction=null, actionLabel=null) {
  const el = $("error");
  el.hidden = !message;
  el.replaceChildren();
  if (!message) return;
  el.append(node("span", message));
  if (retryAction) el.append(button(actionLabel || ui("重试", "Retry"), retryAction, "link"));
}
let page = "settings", data, selected, filter = "", containerFilter = "", featureFilter = "", rows = [], before = 0, revision = 0, timer;
let continuousOn = false, connected = null, profileStale = false;
let historyFacets = {containers: [], features: []};
const tabState = {
  profile: {filter:"", query:"", selected:null},
  history: {filter:"", query:"", selected:null},
};
const featureNames = {
  project: ["项目", "Project"],
  custom_gpt: ["自定义 GPT", "Custom GPT"],
  gem: ["Gem", "Gem"],
  workspace: ["工作区", "Workspace"],
  branch: ["分支", "Branch"],
  fork: ["派生会话", "Forked"],
  canvas: ["Canvas", "Canvas"],
  deep_research: ["深度研究", "Deep Research"],
  code: ["代码执行", "Code"],
  thinking: ["思考摘要", "Thinking"],
  tool: ["工具调用", "Tools"],
  commentary: ["过程说明", "Progress"],
  subagent: ["子代理", "Subagent"],
  attachments: ["附件", "Attachments"],
  archived: ["已归档", "Archived"],
  takeout: ["Takeout", "Takeout"],
};
const featureLabel = tok => Object.hasOwn(featureNames, tok) ? ui(...featureNames[tok]) : tok;
function containerLabel(meta) {
  const name = meta?.container_name || meta?.container_id || meta?.workspace || "";
  if (!name) return "";
  const type = meta?.container_type;
  if (type === "chatgpt_project") return ui("项目：", "Project: ") + name;
  if (type === "custom_gpt") return "GPT: " + name;
  if (type === "gemini_gem") return "Gem: " + name;
  if (type === "workspace") return ui("工作区：", "Workspace: ") + name;
  return name;
}
function renderFacetControls() {
  const bar = $("historyFacetBar");
  if (!bar) return;
  if (page !== "history") {
    bar.hidden = true;
    return;
  }
  const containers = Array.isArray(historyFacets?.containers) ? historyFacets.containers : [];
  const features = Array.isArray(historyFacets?.features) ? historyFacets.features : [];
  const cSel = $("containerFilter");
  const fSel = $("featureFilter");
  if (cSel) {
    cSel.replaceChildren(new Option(ui("全部项目 / 工作区", "All projects / workspaces"), ""));
    const seenC = new Set([""]);
    for (const item of containers) {
      if (!item?.id || seenC.has(item.id)) continue;
      seenC.add(item.id);
      const label = item.name || item.id;
      const platform = sites[item.platform] || (item.type === "workspace" ? ui("工作区", "Workspace") : "");
      const duplicate = containers.some(c => c !== item && c.name === item.name && c.platform === item.platform);
      const suffix = duplicate ? item.id.split(":").pop().slice(0,6) : "";
      cSel.append(new Option([label, platform, suffix].filter(Boolean).join(" · ") + (item.count ? ` (${item.count})` : ""), item.id));
    }
    if (containerFilter && !seenC.has(containerFilter)) {
      cSel.append(new Option(ui("所选项目不可用", "Selected project unavailable"), containerFilter));
    }
    cSel.value = containerFilter;
    cSel.hidden = !containers.length && !containerFilter;
  }
  if (fSel) {
    fSel.replaceChildren(new Option(ui("全部特性", "All features"), ""));
    const seenF = new Set([""]);
    for (const item of features) {
      if (!item?.id || seenF.has(item.id)) continue;
      seenF.add(item.id);
      const label = featureLabel(item.id) + (item.count ? ` (${item.count})` : "");
      fSel.append(new Option(label, item.id));
    }
    if (featureFilter && !seenF.has(featureFilter)) {
      fSel.append(new Option(featureLabel(featureFilter), featureFilter));
    }
    fSel.value = featureFilter;
    fSel.hidden = !features.length && !featureFilter;
  }
  bar.hidden = (!cSel || cSel.hidden) && (!fSel || fSel.hidden);
}
const share = () => data.sharing.map(site => sites[site]).join(ui("、", ", ")) || ui("仅本机", "Local only");
async function manage(action, fields={}) {
  const reply = await native({op:"manage", action, ...fields});
  if (reply.status !== "managed") throw Error();
  return reply;
}
let pinned = null, scoped = false, geminiBound = null, codingState = null, requiredSites = [];
let codingBusy = false;
const notifyBinding = (changes = {}) =>
  chrome.storage.local.set({...changes, memoryBindingChange: crypto.randomUUID()});
async function connectedAccount() {
  // A user's explicit pause also applies to account changes and verification.
  const {continuous} = await chrome.storage.local.get("continuous");
  await notifyBinding(continuous === undefined ? {continuous:true} : {});
  await connect();
  show("settings");
}
async function confirmAccount(site, identity) {
  // Show the actual selection in the extension, never in the chat or native log.
  const tab = await chrome.tabs.getCurrent();
  await chrome.tabs.update(tab.id, {active:true});
  const dialog = $("linkAccount");
  if (dialog.open) return false;
  $("linkTitle").textContent = ui("连接 " + site + " 账号？", "Connect this " + site + " account?");
  $("linkIdentity").textContent = identity;
  dialog.returnValue = "";
  try {
    dialog.showModal();
    await new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
    return dialog.returnValue === "link";
  } finally {
    $("linkIdentity").textContent = "";
  }
}
function lockState() {
  const ready = connected !== false && pinned !== null;
  $("pinChatGPT").hidden = !!pinned;
  $("pinChatGPT").disabled = pinned !== false || !$("pause").hidden;
  $("scopeChatGPT").hidden = !pinned || scoped;
  $("scopeChatGPT").disabled = pinned === null || scoped || !$("pause").hidden;
  $("connectChatGPT").hidden = scoped;
  $("connectChatGPT").disabled = !ready || scoped;
  $("unbindChatGPT").hidden = !pinned;
  $("unbindChatGPT").disabled = !pinned;
  $("bindGemini").disabled = !ready;
  $("bindGemini").textContent = geminiBound ? ui("核对账号", "Verify account") : ui("跳转连接 Gemini", "Connect Gemini");
  $("unbindGemini").hidden = !geminiBound;
  $("unbindGemini").disabled = !geminiBound;
  $("syncHistory").disabled = !data;
  if ($("importHistorySettings")) $("importHistorySettings").disabled = !data;
  $("exportArchive").disabled = !data;
  $("repairClients").disabled = !data || !codingState || codingBusy;
  for (const el of $("codingTools").querySelectorAll("button")) {
    el.disabled = !data || !codingState || codingBusy;
  }
  if ($("projectPauses")) {
    for (const el of $("projectPauses").querySelectorAll("button")) {
      el.disabled = !data || !codingState || codingBusy || el.dataset.locked === "1";
    }
  }
  $("syncChatGPTWeb").disabled = !data || !scoped || !continuousOn;
  $("importSync").disabled = !data;
  $("syncFolder").disabled = !data;
  if ($("webSharingToggle")) {
    const group = codingState?.group;
    const previous = codingState?.resume_group;
    $("webSharingToggle").disabled = !data || !group || !previous || previous === "private" || codingBusy;
    $("webSharingToggle").checked = !!group && group !== "private";
    $("webSharingGroup").textContent = !group ? ui("等待本机程序连接", "Waiting for the local app")
      : !previous ? ui("请更新本机程序后再调整互通设置。", "Update the local app to change sharing settings.")
      : previous === "private" ? ui("无法读取原分组，已保持隔离。", "Previous group unavailable. Sharing stays off.")
      : group === "private" ? ui(`重新开启将恢复「${previous}」组。`, `Turning this on restores group “${previous}”.`)
      : ui(`当前互通组：${group}`, `Current group: ${group}`) + (!scoped && !geminiBound
        ? ui("。请先绑定 ChatGPT 工作区或 Gemini 账号。", ". Link a ChatGPT workspace or Gemini account first.") : "");
  }
  const ps = codingState?.profile_settings;
  const hasGem = ps ? !!ps.gemini_bound : !!geminiBound;
  const targets = ps?.profile_to || data?.sharing || [];
  if ($("autoProfileToggle")) {
    $("autoProfileToggle").disabled = !data || !hasGem;
    $("autoProfileToggle").checked = !!(ps ? ps.auto_profile : data?.automatic);
  }
  if ($("shareChatGPTToggle")) {
    $("shareChatGPTToggle").disabled = !data;
    $("shareChatGPTToggle").checked = targets.includes("chatgpt");
  }
  if ($("shareGeminiToggle")) {
    $("shareGeminiToggle").disabled = !data || !hasGem;
    $("shareGeminiToggle").checked = targets.includes("gemini");
  }
  $("geminiBadge").textContent = geminiBound ? ui("已连接", "Connected") : ui("未连接", "Not connected");
  $("geminiBadge").classList.toggle("ok", !!geminiBound);
  $("chatgptBadge").textContent = scoped ? ui("已连接（严格）", "Connected (strict)") :
    pinned ? ui("已锁定资料", "Profile locked") : ui("未连接", "Not connected");
  $("chatgptBadge").classList.toggle("ok", !!pinned);
  $("profileLock").textContent = pinned === null ? ui("等待本机程序连接", "Waiting for the local app") :
    scoped ? ui("已锁定 ChatGPT 邮箱与工作区", "ChatGPT email and workspace locked") : pinned ? ui("ChatGPT 资料已锁定", "ChatGPT profile locked") : ui("ChatGPT 资料未锁定", "ChatGPT profile unlocked");
}
async function openOrFocusTab(originPattern, targetUrl) {
  const tabs = await chrome.tabs.query({url:originPattern, currentWindow:true});
  const usable = tabs.filter(t => !t.incognito).sort((a,b) => (b.lastAccessed || 0) - (a.lastAccessed || 0))[0];
  if (usable) {
    await chrome.tabs.update(usable.id, {active: true});
    return usable;
  }
  const created = await chrome.tabs.create({url: targetUrl, active: true});
  await new Promise(resolve => {
    const done = (id, info) => {
      if (id === created.id && info.status === "complete") {
        chrome.tabs.onUpdated.removeListener(done);
        resolve();
      }
    };
    chrome.tabs.onUpdated.addListener(done);
    setTimeout(() => { chrome.tabs.onUpdated.removeListener(done); resolve(); }, 10000);
  });
  return created;
}
$("bindGemini").onclick = async () => {
  $("bindGemini").disabled = true;
  error();
  try {
    if (!await chrome.permissions.request({origins:["https://gemini.google.com/*"]})) throw Error();
    const tab = await openOrFocusTab("https://gemini.google.com/*", "https://gemini.google.com/app");
    $("binding").textContent = ui("请在刚打开的 Gemini 页面登录你的个人账号，正在自动核验…", "Sign in to your personal Gemini account in the opened tab. Verifying…");
    const [frame] = await chrome.scripting.executeScript({target:{tabId:tab.id}, files:["managed.js"]});
    const [proof] = await chrome.scripting.executeScript({
      target:{tabId:tab.id, documentIds:[frame.documentId]},
      func: async () => {
        const end = Date.now() + 60000;
        while (Date.now() < end) {
          const email = memoryGeminiIdentity();
          if (email) return {email, digest:await memoryDigest(email)};
          await new Promise(r => setTimeout(r, 300));
        }
        return null;
      }
    });
    if (!proof?.result) throw Error();
    const {email, digest} = proof.result;
    if (!geminiBound && !await confirmAccount("Gemini", email)) {
      await connect();
      show("settings");
      return;
    }
    const [current] = await chrome.scripting.executeScript({
      target:{tabId:tab.id, documentIds:[frame.documentId]},
      func:async () => memoryDigest(memoryGeminiIdentity() || "")
    });
    if (current?.result !== digest) throw Error();
    const res = await native(geminiBound ? {op:"binding"} : {op:"bind-gemini", digest});
    if (res.status !== "binding" || res.gemini_digest !== digest) throw Error();
    geminiBound = true;
    await connectedAccount();
    $("binding").textContent = ui("Gemini 账号核对成功。", "Gemini account verified.");
  } catch {
    error(geminiBound ? ui("无法核对当前 Gemini 账号。请检查登录状态。要更换账号，请先解绑。",
      "Could not verify this Gemini account. Check sign-in. Disconnect first to change accounts.") :
      ui("未能自动绑定 Gemini。请确认已在 Gemini 登录个人账号且页面顶部账号图标可见。", "Could not bind Gemini. Ensure you are signed in to Gemini and the account icon is visible."));
  }
  lockState();
};
$("unbindGemini").onclick = async () => {
  $("unbindGemini").disabled = true;
  error();
  try {
    const res = await native({op:"unbind-gemini"});
    if (res.status !== "binding") throw Error();
    geminiBound = false;
    await notifyBinding();
    await connect();
    show("settings");
  } catch {
    error(ui("解绑 Gemini 失败，请重试。", "Could not disconnect Gemini. Try again."));
  }
  lockState();
};
$("unbindChatGPT").onclick = async () => {
  $("unbindChatGPT").disabled = true;
  error();
  try {
    const res = await native({op:"unbind-chatgpt"});
    if (res.status !== "binding") throw Error();
    pinned = false;
    scoped = false;
    await notifyBinding();
    await connect();
    show("settings");
  } catch {
    error(ui("解绑 ChatGPT 失败，请重试。", "Could not disconnect ChatGPT. Try again."));
  }
  lockState();
};
$("connectChatGPT").onclick = async () => {
  $("connectChatGPT").disabled = true;
  error();
  try {
    if (!await chrome.permissions.request({origins:["https://chatgpt.com/*"]})) throw Error();
    const tab = await openOrFocusTab("https://chatgpt.com/*", "https://chatgpt.com/");
    $("profileLock").textContent = ui("请在刚打开的 ChatGPT 页面展开侧栏，点击左下角头像菜单并悬停姓名显示邮箱与工作区…", "In the ChatGPT tab, expand the sidebar, open the profile menu and hover over your name to show email and workspace…");
    const [frame] = await chrome.scripting.executeScript({target:{tabId:tab.id}, files:["managed.js"]});
    const [proof] = await chrome.scripting.executeScript({
      target:{tabId:tab.id, documentIds:[frame.documentId]},
      func: async () => {
        const end = Date.now() + 60000;
        while (Date.now() < end) {
          const key = memoryChatGPTIdentity();
          const scope = key && memoryChatGPTMenu();
          if (key && scope) {
            const profile = await memoryDigest(key);
            const digest = "scope:" + await memoryDigest(JSON.stringify([key, scope]));
            if (memoryChatGPTMenu() === scope && memoryChatGPTIdentity() === key)
              return {scope, profile, digest};
          }
          await new Promise(r => setTimeout(r, 250));
        }
        return null;
      }
    });
    if (!proof?.result) throw Error();
    const {scope, profile, digest} = proof.result;
    if (!await confirmAccount("ChatGPT", JSON.parse(scope).join(" · "))) {
      lockState();
      return;
    }
    const res = await native({op:"scope-chatgpt", profile, digest});
    if (res.chatgpt_digest !== digest) throw Error();
    scoped = true;
    pinned = true;
    await connectedAccount();
  } catch {
    error(ui("未能完成 ChatGPT 连接。请确认已登录、展开侧栏，并悬停左下角个人资料菜单显示邮箱与工作区。", "Could not connect ChatGPT. Sign in, expand the sidebar and hover over your profile menu to show email and workspace."));
  }
  lockState();
};
function isNewerSemver(candidate, current) {
  if (typeof candidate !== "string" || typeof current !== "string") return false;
  const a = candidate.split(".").map(n => parseInt(n, 10) || 0);
  const b = current.split(".").map(n => parseInt(n, 10) || 0);
  const len = Math.max(a.length, b.length);
  for (let i = 0; i < len; i++) {
    const av = a[i] || 0, bv = b[i] || 0;
    if (av !== bv) return av > bv;
  }
  return false;
}
function renderVersionStatus() {
  const notice = $("versionNotice");
  const infoEl = $("versionInfo");
  const runningExt = chrome.runtime?.getManifest?.()?.version || "";
  const bundledExt = codingState?.bundled_extension_version || "";
  const appVer = codingState?.app_version || "";
  if (infoEl) {
    const parts = [];
    if (appVer) parts.push(ui(`本机程序 v${appVer}`, `Local app v${appVer}`));
    if (runningExt) parts.push(ui(`浏览器扩展 v${runningExt}`, `Browser extension v${runningExt}`));
    infoEl.textContent = parts.join(" · ");
    infoEl.hidden = !parts.length;
  }
  if (!notice) return;
  notice.replaceChildren();
  if (runningExt && bundledExt && isNewerSemver(bundledExt, runningExt)) {
    const extUrl = /\bEdg\//.test(navigator.userAgent) ? "edge://extensions" : "chrome://extensions";
    const card = node("div", null, "tool-card");
    const msg = ui(
      `本机程序已更新${appVer ? `到 v${appVer}` : ""}，当前浏览器扩展仍为旧版 v${runningExt}（新版 v${bundledExt} 已就绪）。请打开 ${extUrl} 给 Memory 点一次刷新图标即可生效，无需重装。`,
      `Local app was updated${appVer ? ` to v${appVer}` : ""}, while the loaded extension is still v${runningExt} (v${bundledExt} ready). Open ${extUrl} and click Reload on Memory to apply — no reinstall needed.`
    );
    const copyUrlBtn = button(ui(`复制 ${extUrl}`, `Copy ${extUrl}`), async () => {
      try {
        await navigator.clipboard.writeText(extUrl);
        copyUrlBtn.textContent = ui("已复制地址", "Copied URL");
        setTimeout(() => { copyUrlBtn.textContent = ui(`复制 ${extUrl}`, `Copy ${extUrl}`); }, 2200);
      } catch {}
    }, "primary");
    card.append(node("p", msg, "meta"), copyUrlBtn);
    notice.append(card);
  }
}
function renderStatusOverview() {
  renderVersionStatus();
  const stats = codingState?.stats;
  if ($("statWeb")) {
    $("statWeb").textContent = stats
      ? ui(`${stats.web_conversations} 段 (${stats.web_messages} 条)`, `${stats.web_conversations} (${stats.web_messages})`)
      : "—";
  }
  if ($("statCoding")) {
    $("statCoding").textContent = stats
      ? ui(`${stats.coding_conversations} 段 (${codingState.workspaces || 0} 项目)`, `${stats.coding_conversations} (${codingState.workspaces || 0} proj)`)
      : "—";
  }
  if ($("statProfiles")) {
    const count = stats ? stats.profiles : (data?.entries ? data.entries.length : null);
    $("statProfiles").textContent = count === null ? "—" : ui(`${count} 条`, `${count}`);
  }
  if ($("statGroup")) {
    const g = codingState?.group;
    $("statGroup").textContent = !g ? "—"
      : g === "default" ? ui("默认组", "Default group")
      : g === "private" ? ui("私密隔离", "Private only")
      : g;
  }
}
function renderAutoNotices() {
  const host = $("autoNotices");
  if (!host) return;
  host.replaceChildren();
  const legacy = codingState?.legacy_chatgpt;
  if (legacy && legacy.conversations > 0 && legacy.scoped) {
    const card = node("div", null, "tool-card");
    const msg = ui(
      `检测到 ${legacy.conversations} 段旧版 ChatGPT 记录（${legacy.messages} 条消息）尚未归属到当前已锁定账号，合并后 Codex 等编程工具即可立即检索。`,
      `Detected ${legacy.conversations} legacy ChatGPT conversations (${legacy.messages} messages) not yet linked to your locked account. Link them so Codex and other coding tools can search them.`
    );
    const act = button(ui("一键合并到当前账号", "Link to current account"), () => {
      $("confirmTitle").textContent = ui("合并旧版 ChatGPT 记录", "Link legacy ChatGPT chats");
      $("consequence").textContent = ui(
        `旧记录缺少账号和工作区标识。请先核对全部 ${legacy.conversations} 段记录都属于当前个人账号与工作区。归属后，同组已授权工具可能引用这些内容。确认合并吗？`,
        `These ${legacy.conversations} chats lack account and workspace identifiers. Check that all belong to this account and workspace. Authorized tools in the same group may then use them. Link these chats?`
      );
      $("remove").textContent = ui("确认合并", "Confirm link");
      $("remove").onclick = async () => {
        $("remove").disabled = true;
        error();
        try {
          const res = await manage("migrateLegacyChatGPT");
          $("confirm").close();
          codingState = res;
          renderCodingTools();
          const m = res.migrated || {};
          $("dataStatus").textContent = ui(
            `已合并 ${m.conversations || 0} 段旧版 ChatGPT 记录（${m.migrated || 0} 条消息），共享范围以当前设置为准。`,
            `Linked ${m.conversations || 0} legacy ChatGPT conversations (${m.migrated || 0} messages) to your locked account.`
          );
        } catch {
          $("confirm").close();
          error(ui("合并旧版 ChatGPT 记录失败，请重试。", "Could not link legacy ChatGPT conversations."));
        } finally {
          $("remove").disabled = false;
        }
      };
      $("confirm").showModal();
    }, "primary");
    card.append(node("p", msg, "meta"), act);
    host.append(card);
  }
  const exportsList = Array.isArray(codingState?.detected_exports) ? codingState.detected_exports : [];
  for (const item of exportsList.slice(0, 3)) {
    const card = node("div", null, "tool-card");
    const siteName = item.platform === "chatgpt" ? "ChatGPT" : "Gemini";
    const msg = ui(
      `在下载目录检测到 ${siteName} 导出包「${item.name}」。导入前请核对账号与工作区，文件可能包含在本机标为私聊的内容。`,
      `Found ${siteName} export “${item.name}”. Check the account and workspace before importing. Exports may include locally private chats.`
    );
    const btn = button(ui("一键自动导入", "Import automatically"), async () => {
      btn.disabled = true;
      error();
      try {
        const res = await manage("importDetectedExport", {path: item.path, platform: item.platform});
        codingState = res;
        renderCodingTools();
        const imp = res.imported || {};
        $("dataStatus").textContent = ui(
          `已自动导入 ${item.name}：新增 ${imp.imported || 0} 条消息、未变 ${imp.unchanged || 0} 条。`,
          `Imported ${item.name}: ${imp.imported || 0} new messages, ${imp.unchanged || 0} unchanged.`
        );
      } catch {
        error(ui("自动导入该导出包失败，请确认账号已绑定且文件完整。", "Could not import this export. Check account binding and file integrity."));
      } finally {
        btn.disabled = false;
      }
    }, "primary");
    card.append(node("p", msg, "meta"), btn);
    host.append(card);
  }
}
function renderCliReference() {
  const host = $("cliCommands");
  if (!host) return;
  host.replaceChildren();
  const cliPrefix = codingState?.cli_prefix || "mem-coding";
  const rows = [
    {label: ui("单独隔离某个项目（不开启采集）", "Isolate one project (without changing capture)"), cmd: `${cliPrefix} project-group private`},
    {label: ui("命令行导出备份", "CLI backup export"), cmd: "mem export memory-backup.zip"},
    {label: ui("命令行共享目录同步", "CLI folder sync"), cmd: "mem sync folder <shared-folder>"},
  ];
  for (const item of rows) {
    const line = node("div", null, "cli-item");
    const code = node("code", item.cmd);
    const copyBtn = button(ui("复制", "Copy"), async () => {
      try {
        await navigator.clipboard.writeText(item.cmd);
        copyBtn.textContent = ui("已复制", "Copied");
        setTimeout(() => { copyBtn.textContent = ui("复制", "Copy"); }, 1800);
      } catch {}
    }, "edit");
    line.append(code, copyBtn);
    host.append(line);
  }
}
function codingFeedback(message) {
  $("codingFeedback").textContent = message;
  $("codingFeedback").hidden = !message;
}
async function changeCodingMode(key, mode) {
  if (codingBusy) return;
  codingBusy = true;
  lockState();
  error();
  codingFeedback(ui(`正在更新 ${sites[key]} 的授权…`, `Updating ${sites[key]} permissions…`));
  const enabled = mode !== "off";
  try {
    const request = {client:key, enabled, sync:mode === "capture"};
    if (enabled && mode !== "manual") request.mode = mode;
    const res = await manage("toggleCoding", request);
    codingState = res;
    renderCodingTools();
    const outcome = res.configured?.[key];
    if (res.clients[key].mode !== mode || (enabled && outcome && outcome !== "configured")) {
      codingFeedback(ui(`${sites[key]} 授权未按要求更改，请检查工具配置和文件权限后重试。`,
        `Could not change ${sites[key]} access. Check tool settings and file permissions, then retry.`));
    } else if (!enabled && outcome === "error") {
      codingFeedback(ui(`已关闭 ${sites[key]} 全局授权，但未能移除全部工具配置。请检查项目例外和插件设置。`,
        `Global access for ${sites[key]} is off. Some settings remain. Check project permissions and plugins.`));
    } else if (!enabled) {
      codingFeedback(ui(`已关闭 ${sites[key]} 的全局授权。单独设置的项目仍以项目授权为准。`,
        `Global access for ${sites[key]} is off. Project-specific grants still apply.`));
    } else if (res.synced?.errors) {
      codingFeedback(ui(`${sites[key]} 已授权，有 ${res.synced.errors} 项历史未同步，请重试。`,
        `${sites[key]} permissions saved. Retry sync for ${res.synced.errors} failed items.`));
    } else if (!outcome) {
      codingFeedback(ui("已保存授权。自定义环境需自行配置客户端。", "Access saved. Configure the client in your custom environment."));
    } else {
      const summary = res.synced ? ui(` 同步了 ${res.synced.imported || 0} 条消息、${res.synced.originals || 0} 个原件。`,
        ` Synced ${res.synced.imported || 0} messages and ${res.synced.originals || 0} originals.`) : "";
      codingFeedback(ui(`已更新授权，请重启 ${sites[key]}。`, `Access updated. Restart ${sites[key]} to apply.`) + summary);
    }
  } catch {
    codingFeedback(ui("无法确认授权状态，请刷新后检查本机程序是否连接。", "Could not verify access. Refresh and check the local app."));
  } finally {
    codingBusy = false;
    lockState();
  }
}
async function toggleProjectPause(workspaceId, name, paused) {
  if (codingBusy) return;
  codingBusy = true;
  lockState();
  error();
  codingFeedback(paused
    ? ui(`正在暂停项目「${name}」…`, `Pausing project “${name}”…`)
    : ui(`正在恢复项目「${name}」…`, `Resuming project “${name}”…`));
  try {
    codingState = await manage("toggleProjectPause", {workspace_id: workspaceId, paused});
    renderCodingTools();
    codingFeedback(paused
      ? ui(`已暂停项目「${name}」。暂停期间的新记录不会自动补录，各工具原有权限已保留。`,
           `Paused project “${name}”. New logs during pause are skipped on resume; client permissions are preserved.`)
      : ui(`已恢复项目「${name}」，恢复各工具原有权限并跳过暂停期间的记录。`,
           `Resumed project “${name}” with prior client permissions; paused-window logs remain skipped.`));
  } catch {
    codingFeedback(ui("项目暂停状态未确认，请刷新后核对。", "Project pause state not confirmed. Refresh to check."));
  } finally {
    codingBusy = false;
    lockState();
  }
}
async function toggleProjectGroup(workspaceId, name, enabled) {
  if (codingBusy) return;
  codingBusy = true;
  lockState();
  error();
  codingFeedback(enabled
    ? ui(`正在恢复项目「${name}」的跨工具互通…`, `Restoring sharing for project “${name}”…`)
    : ui(`正在将项目「${name}」设为私密隔离…`, `Isolating project “${name}” as private…`));
  try {
    codingState = await manage("setProjectGroup", {workspace_id: workspaceId, enabled});
    renderCodingTools();
    const updated = (codingState?.projects || []).find(p => p.id === workspaceId);
    const groupName = updated?.group || (enabled ? "default" : "private");
    codingFeedback(enabled
      ? ui(`已恢复项目「${name}」互通（当前组：${groupName}）。`,
           `Restored sharing for project “${name}” (group: ${groupName}).`)
      : ui(`已将项目「${name}」设为私密隔离，仅本项目内可用，不与网页或其他项目互通。`,
           `Project “${name}” is now isolated (private) and will not share with web chats or other projects.`));
  } catch {
    codingFeedback(ui("项目共享分组未确认，请刷新后核对。", "Project sharing group not confirmed. Refresh to check."));
  } finally {
    codingBusy = false;
    lockState();
  }
}
function renderProjectPauses() {
  const host = $("projectPauses");
  if (!host) return;
  host.replaceChildren();
  const items = Array.isArray(codingState?.projects) ? codingState.projects : [];
  host.hidden = !items.length;
  if (!items.length) return;
  for (const proj of items) {
    const row = node("div", null, "action-row");
    const copy = node("div", null, "action-copy");
    const isPrivate = proj.group === "private";
    const groupLabel = proj.group === "default" ? ui("默认组", "Default group")
      : isPrivate ? ui("私密隔离", "Private only") : proj.group;
    const statusText = proj.paused
      ? ui(`已暂停 · ${groupLabel}`, `Paused · ${groupLabel}`)
      : ui(`${groupLabel} · ${proj.active_clients.length} 个工具运行中`,
           `${groupLabel} · ${proj.active_clients.length} active tool(s)`);
    copy.append(node("strong", proj.name), node("small", statusText, "meta"));
    const btns = node("div", null, "actions wrap");
    const canRestore = !isPrivate || (proj.resume_group && proj.resume_group !== "private");
    const isoBtn = button(
      isPrivate ? ui("恢复互通", "Restore sharing") : ui("设为私密", "Isolate"),
      () => toggleProjectGroup(proj.id, proj.name, isPrivate),
      "edit"
    );
    if (!canRestore) isoBtn.dataset.locked = "1";
    isoBtn.disabled = !data || codingBusy || !canRestore;
    const btn = button(
      proj.paused ? ui("恢复本项目", "Resume project") : ui("暂停本项目", "Pause project"),
      () => toggleProjectPause(proj.id, proj.name, !proj.paused),
      proj.paused ? "primary" : "edit"
    );
    btn.disabled = !data || codingBusy;
    btns.append(isoBtn, btn);
    row.append(copy, btns);
    host.append(row);
  }
}
function renderCodingTools() {
  renderStatusOverview();
  renderAutoNotices();
  renderCliReference();
  renderProjectPauses();
  const host = $("codingTools");
  if (!host) return;
  host.replaceChildren();
  const list = codingState?.clients || {};
  const labels = {off:ui("关闭", "Off"), manual:ui("手动调用", "Manual"),
    recall:ui("仅召回", "Recall only"), capture:ui("保存并同步", "Save & sync"),
    unknown:ui("配置不可读", "Unavailable")};
  for (const key of ["codex", "claude", "antigravity", "opencode"]) {
    const info = list[key] || {};
    const mode = info.mode || (info.enabled ? (info.capture ? "capture" : "recall") : "off");
    const card = node("div", null, "tool-card");
    const head = node("div", null, "tool-head");
    const badge = node("span", codingState ? labels[mode] : "—", "pill" + (info.enabled ? " ok" : ""));
    head.append(node("strong", sites[key]), badge);
    card.append(head);
    const on = info.project_enabled || 0, off = info.project_disabled || 0;
    if (on || off) card.append(node("small", ui(`项目例外：${on} 开 / ${off} 关`, `Project overrides: ${on} on / ${off} off`), "meta"));
    if (info.manual_save) card.append(node("small", ui("另有手动保存授权", "Manual saves also allowed"), "meta"));
    if (!info.mode || mode === "unknown") {
      if (codingState) card.append(node("small", ui("请检查本机程序版本和授权设置。", "Check local app version and permissions."), "meta"));
    } else {
      const row = node("div", null, "actions wrap");
      const previous = mode === "off" ? info.resume_mode : null;
      const options = ["recall", "capture"].filter(v => v !== mode && v !== previous);
      if (previous) options.unshift(previous);
      if (info.enabled) options.push("off");
      for (const next of options) {
        const text = next === "off" ? ui("断开连接", "Disconnect")
          : next === previous ? ui(`恢复${labels[next]}`, `Resume: ${labels[next]}`)
          : labels[next];
        const btn = button(text, () => changeCodingMode(key, next), next === previous ? "primary" : "");
        btn.disabled = !data || codingBusy;
        row.append(btn);
      }
      card.append(row);
    }
    host.append(card);
  }
}
$("webSharingToggle").onchange = async () => {
  if (codingBusy) return;
  const enabled = $("webSharingToggle").checked;
  codingBusy = true;
  lockState();
  error();
  try {
    codingState = await manage("setWebGroup", {enabled});
    renderCodingTools();
    codingFeedback(enabled
      ? ui(`已恢复互通组「${codingState.group}」。`, `Restored sharing group “${codingState.group}”.`)
      : ui("已关闭与编程工具互通。授权的网页之间仍可接续。", "Coding tools are isolated. Authorized web chats can still share."));
  } catch {
    codingFeedback(ui("互通设置未确认，请刷新后核对。", "Sharing change not confirmed. Refresh to check."));
  } finally {
    codingBusy = false;
    lockState();
  }
};
async function saveProfileSettings() {
  const autoEl = $("autoProfileToggle");
  const gptEl = $("shareChatGPTToggle");
  const gemEl = $("shareGeminiToggle");
  autoEl.disabled = gptEl.disabled = gemEl.disabled = true;
  error();
  const profile_to = [];
  if (gptEl.checked) profile_to.push("chatgpt");
  if (gemEl.checked) profile_to.push("gemini");
  const payload = {profile_to};
  if (geminiBound || codingState?.profile_settings?.gemini_bound) {
    payload.auto_profile = autoEl.checked;
  }
  try {
    const res = await manage("updateProfileSettings", payload);
    if (res.clients) codingState = res;
    if (data) {
      data.automatic = !!res.automatic;
      data.sharing = res.sharing || profile_to;
      $("scope").textContent = ui("自动整理", "Auto") + (data.automatic ? ui("已开启", " enabled") : ui("已关闭", " disabled")) + ui("　·　个人资料共享范围　", " · Profile sharing · ") + share();
    }
    renderCodingTools();
  } catch {
    error(ui("保存个人记忆设置失败（开启自动整理或 Gemini 共享前需先连接 Gemini）。", "Could not save profile settings (connect Gemini first to enable auto-organization or Gemini sharing)."));
  } finally {
    lockState();
  }
}
$("autoProfileToggle").onchange = saveProfileSettings;
$("shareChatGPTToggle").onchange = saveProfileSettings;
$("shareGeminiToggle").onchange = saveProfileSettings;
$("repairClients").onclick = async () => {
  const btn = $("repairClients");
  btn.disabled = true;
  error();
  try {
    const res = await manage("repairClients");
    codingState = res;
    renderCodingTools();
    const ok = Object.entries(res.configured || {}).filter(([, v]) => v === "configured").map(([k]) => sites[k] || k);
    const failed = Object.entries(res.configured || {}).filter(([, v]) => v !== "configured").map(([k]) => sites[k] || k);
    if (failed.length) {
      error(ui(`未能配置 ${failed.join("、")}，请检查文件权限和已有插件。`,
        `Could not configure ${failed.join(", ")}. Check permissions and existing plugins.`));
    }
    $("dataStatus").textContent = ok.length
      ? ui(`已自动配置 ${ok.join("、")} 的 MCP 与 Hook，重启对应工具即可生效。`,
           `Auto-configured MCP and hooks for ${ok.join(", ")}. Restart those tools to apply.`)
      : ui("本次没有写入新的编程工具配置。", "No new coding tool settings were written.");
  } catch {
    error(ui("写入编程工具配置失败，请确认本机程序已连接。", "Could not update coding tool configs."));
  } finally {
    btn.disabled = !data;
  }
};
$("syncChatGPTWeb").onclick = async () => {
  const btn = $("syncChatGPTWeb");
  btn.disabled = true;
  error();
  try {
    if (!await chrome.permissions.request({origins:["https://chatgpt.com/*"]})) throw Error();
    const tab = await openOrFocusTab("https://chatgpt.com/*", "https://chatgpt.com/");
    $("dataStatus").textContent = ui("正在从已登录的 ChatGPT 页面增量同步历史对话…", "Incrementally syncing history from your signed-in ChatGPT tab…");
    let res = await chrome.tabs.sendMessage(tab.id, {memorySyncChatGPT: true}).catch(() => null);
    if (!res) {
      await new Promise(r => setTimeout(r, 1500));
      res = await chrome.tabs.sendMessage(tab.id, {memorySyncChatGPT: true}).catch(() => null);
    }
    codingState = await manage("codingStatus").catch(() => codingState);
    renderCodingTools();
    if (res?.status === "ok") {
      $("dataStatus").textContent = ui(
        `ChatGPT 网页历史同步完成：新增/更新 ${res.synced || 0} 段、已是最新 ${res.skipped || 0} 段。`,
        `ChatGPT web sync complete: ${res.synced || 0} synced, ${res.skipped || 0} already up to date.`
      );
    } else if (res?.status === "partial") {
      $("dataStatus").textContent = ui(`本次同步 ${res.synced || 0} 段，可能还有较早的记录。可再次同步。`,
        `Synced ${res.synced || 0} chats. Earlier chats may remain. Run sync again to continue.`);
    } else if (res?.status === "locked") {
      $("dataStatus").textContent = ui(
        "无法确认 ChatGPT 账号与工作区，同步已暂停。请核对账号，在个人资料菜单悬停姓名再试。",
        "Could not verify the ChatGPT account and workspace. Sync paused. Check the account and hover over your name in the profile menu."
      );
    } else {
      $("dataStatus").textContent = ui(
        "网页历史同步未完成。请检查登录、授权和采集状态，或从对话记录页导入自己的导出包。",
        "Web history sync did not finish. Check sign-in, permissions and capture status, or import your own export from Conversations."
      );
    }
  } catch {
    error(ui("无法触发 ChatGPT 网页历史同步，请确认已开启采集并登录 ChatGPT。", "Could not run ChatGPT web sync. Make sure capture is on and you are signed in to ChatGPT."));
  } finally {
    btn.disabled = !data || !scoped || !continuousOn;
  }
};
$("syncHistory").onclick = async () => {
  const btn = $("syncHistory");
  btn.disabled = true;
  error();
  try {
    const res = await manage("syncHistory");
    const s = res.synced || {};
    codingState = await manage("codingStatus").catch(() => codingState);
    renderCodingTools();
    if (s.errors) {
      $("dataStatus").textContent = ui(`已新增 ${s.imported || 0} 条消息，${s.errors} 项未同步，请重试。`,
        `Added ${s.imported || 0} messages. ${s.errors} items failed to sync. Retry sync.`);
      return;
    }
    $("dataStatus").textContent = ui(
      `本机编程历史同步完成：新增 ${s.imported || 0} 条消息、${s.originals || 0} 个原件（未变 ${s.unchanged || 0}，跳过 ${s.skipped || 0}）。`,
      `Sync complete: ${s.imported || 0} new messages, ${s.originals || 0} originals (${s.unchanged || 0} unchanged, ${s.skipped || 0} skipped).`
    );
  } catch {
    error(ui("同步本地编程历史失败，请重试。", "Could not sync local coding history."));
  } finally {
    btn.disabled = !data;
  }
};
$("exportArchive").onclick = async () => {
  const btn = $("exportArchive");
  btn.disabled = true;
  error();
  try {
    const res = await manage("exportArchive", {language: locale});
    if (res.exported) {
      const c = res.counts || {};
      $("dataStatus").textContent = ui(
        `备份已导出：${c.conversations || 0} 段对话、${c.messages || 0} 条消息、${c.profile_entries || 0} 条个人记忆、${c.originals || 0} 个原件。`,
        `Backup exported: ${c.conversations || 0} conversations, ${c.messages || 0} messages, ${c.profile_entries || 0} memories, ${c.originals || 0} originals.`
      );
    }
  } catch {
    error(ui("导出备份失败，请检查目标目录写入权限后重试。", "Export failed. Check destination folder permissions and try again."));
  } finally {
    btn.disabled = !data;
  }
};
function pendingWithdrawals(summary) {
  const count = summary.tombstones_deferred || 0;
  if (count) error(ui(`有 ${count} 条撤销记录尚未生效。请恢复原账号和授权后再次同步。`,
    `${count} withdrawals are pending. Sync again with the original account and permissions.`));
}
$("importSync").onclick = async () => {
  const btn = $("importSync");
  btn.disabled = true;
  error();
  try {
    const res = await manage("importSync", {language: locale});
    if (res.imported) {
      profileStale = true;
      const s = res.summary || {};
      pendingWithdrawals(s);
      codingState = await manage("codingStatus").catch(() => codingState);
      renderCodingTools();
      $("dataStatus").textContent = ui(
        `已合并来自 ${s.source_device || "其他设备"} 的记忆。新增 ${s.imported || 0} 条消息、${s.profiles_added || 0} 条个人记忆、${s.originals || 0} 个原件。跳过 ${s.skipped || 0} 条消息、${s.profiles_skipped || 0} 条个人记忆。`,
        `Merged from ${s.source_device || "other device"}. Added ${s.imported || 0} messages, ${s.profiles_added || 0} memories, ${s.originals || 0} originals. Skipped ${s.skipped || 0} messages and ${s.profiles_skipped || 0} memories.`
      );
    }
  } catch {
    error(ui("导入其他设备同步包失败，请确认文件是 Memory 导出的 ZIP。", "Could not import sync bundle. Verify it is a Memory export ZIP."));
  } finally {
    btn.disabled = !data;
  }
};
$("syncFolder").onclick = async () => {
  const btn = $("syncFolder");
  btn.disabled = true;
  error();
  try {
    const res = await manage("syncFolder", {language: locale});
    if (res.synced) {
      profileStale = true;
      const s = res.summary || {};
      const m = s.merged || {};
      pendingWithdrawals(m);
      const devCount = (s.imported_devices || []).length;
      codingState = await manage("codingStatus").catch(() => codingState);
      renderCodingTools();
      $("dataStatus").textContent = ui(
        `已导出本机快照，合并 ${devCount} 台其他设备。新增 ${m.imported || 0} 条消息、${m.profiles_added || 0} 条个人记忆。跳过 ${m.skipped || 0} 条消息、${m.profiles_skipped || 0} 条个人记忆。`,
        `Exported this device and merged ${devCount} other device(s). Added ${m.imported || 0} messages and ${m.profiles_added || 0} memories. Skipped ${m.skipped || 0} messages and ${m.profiles_skipped || 0} memories.`
      );
    }
  } catch {
    error(ui("共享文件夹同步失败，请检查目录读写权限后重试。", "Folder sync failed. Check folder permissions and try again."));
  } finally {
    btn.disabled = !data;
  }
};
$("pinChatGPT").onclick = $("scopeChatGPT").onclick = async event => {
  const strict = event.currentTarget.id === "scopeChatGPT";
  $("pinChatGPT").disabled = $("scopeChatGPT").disabled = true;
  error();
  try {
    if (!await chrome.permissions.request({origins:["https://chatgpt.com/*"]})) throw Error();
    const tabs = await chrome.tabs.query({url:"https://chatgpt.com/*"});
    if (tabs.length !== 1 || tabs[0].incognito || (await chrome.storage.local.get("continuous")).continuous)
      throw Error();
    const tabId = tabs[0].id;
    const [frame] = await chrome.scripting.executeScript({target:{tabId},files:["managed.js"]});
    if (strict) $("profileLock").textContent = ui("请回到 ChatGPT 打开资料菜单，悬停姓名以显示邮箱和当前工作区。", "Return to ChatGPT, open the profile menu and hover over your name to show your email and workspace.");
    const [proof] = await chrome.scripting.executeScript({
      target:{tabId,documentIds:[frame.documentId]},args:[strict],func:async strict => {
        const key = memoryChatGPTIdentity();
        if (!key) return null;
        const profile = await memoryDigest(key);
        if (!strict) return {op:"pin-chatgpt",digest:profile};
        const end = Date.now() + 60000;
        while (Date.now() < end && memoryChatGPTIdentity() === key) {
          const scope = memoryChatGPTMenu();
          if (scope) {
            const digest = "scope:" + await memoryDigest(JSON.stringify([key,scope]));
            if (memoryChatGPTMenu() === scope && memoryChatGPTIdentity() === key)
              return {op:"scope-chatgpt",profile,digest};
          }
          await new Promise(resolve => setTimeout(resolve, 200));
        }
        return null;
      }});
    if (!proof.result || (await chrome.storage.local.get("continuous")).continuous) throw Error();
    const result = await native(proof.result);
    if (result.chatgpt_digest !== proof.result.digest) throw Error();
    scoped = strict;
    pinned = true;
    await notifyBinding();
  } catch {
    error(ui("无法锁定。请暂停采集，仅打开一个 ChatGPT 页面并展开侧栏。需要可识别的头像和资料栏文字。", "Could not lock. Pause capture, keep one ChatGPT tab open and expand its sidebar. The avatar and profile text must be visible."));
  }
  lockState();
};
function display(on) {
  continuousOn = on;
  $("enable").disabled = false;
  $("enable").hidden = on;
  $("pause").hidden = !on;
  $("pause").disabled = !on;
  lockState();
  const state = $("state");
  if (connected === false) {
    state.textContent = ui("未连接", "Disconnected");
    state.classList.remove("on");
    state.classList.add("err");
  } else if (connected === null) {
    state.textContent = ui("连接中", "Connecting");
    state.classList.remove("on", "err");
  } else if (on && !geminiBound && !pinned && requiredSites.length === 2) {
    state.textContent = ui("待绑定账号", "Connect an account");
    state.classList.remove("on", "err");
  } else {
    state.textContent = on ? ui("采集中", "Capturing") : ui("网页已暂停", "Web paused");
    state.classList.toggle("on", on);
    state.classList.remove("err");
  }
  if ($("codingFeedback") && !codingBusy && codingState) {
    const activeTools = Object.entries(codingState.clients || {})
      .filter(([, info]) => info?.enabled)
      .map(([k]) => sites[k] || k);
    if (!on && activeTools.length && !$("codingFeedback").textContent) {
      codingFeedback(ui(
        `网页采集已暂停，但 ${activeTools.join("、")} 仍按各自授权运行；如需停用单个项目请在下方点“暂停本项目”。`,
        `Web capture is paused, while ${activeTools.join(", ")} still follow their own grants. Pause individual projects below if needed.`
      ));
    }
  }
}
$("identity").textContent = chrome.runtime.id;
chrome.storage.local.get("continuous").then(s => display(s.continuous === true));
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.continuous) display(changes.continuous.newValue === true);
});
$("enable").onclick = async () => {
  $("enable").disabled = true;
  error();
  try {
    const origins = chrome.runtime.getManifest().optional_host_permissions.filter(pattern =>
      pattern.includes("chatgpt.com") ? pinned || !requiredSites.includes("chatgpt") :
        geminiBound || !requiredSites.includes("gemini"));
    if (!origins.length) {
      display(false);
      error(ui("请先连接一个网页账号。", "Connect a web account first."),
        () => { show("settings"); $("connectChatGPT")?.focus(); },
        ui("前往连接账号", "Connect account"));
      return;
    }
    if (!await chrome.permissions.request({origins})) throw Error();
    const reply = await native({op:"binding"});
    if (reply.status !== "binding") throw Error();
    await chrome.storage.local.set({continuous:true});
    display(true);
  } catch {
    display(false);
    error(ui("未能开启。请检查已连接网站的权限、本机程序和扩展 ID。", "Could not start. Check site permissions, the local app and the extension ID."));
  }
};
$("pause").onclick = () => chrome.storage.local.set({continuous:false});
async function connect() {
  error();
  data = null;
  connected = null;
  display(continuousOn);
  show("settings");
  try {
    const binding = await native({op:"binding"});
    if (binding.status !== "binding") throw Error();
    geminiBound = !!binding.gemini_digest;
    requiredSites = binding.require_binding || [];
    pinned = !!binding.chatgpt_digest;
    scoped = !!binding.chatgpt_digest?.startsWith("scope:");
    lockState();
    $("binding").textContent = binding.gemini_digest ? ui("Gemini 已限定账号，匹配后才会连接。", "Gemini connects only when the account matches.") :
      requiredSites.includes("gemini") ? ui("连接账号后才会采集 Gemini。", "Connect an account to capture Gemini chats.") :
      ui("Gemini 未限定账号，请勿混用账号。", "Gemini is not locked to one account. Avoid switching accounts.");
    $("connection").textContent = ui("本机程序已连接", "Local app connected");
    try {
      data = await manage("list");
    } catch {
      connected = false;
      display(continuousOn);
      $("scope").textContent = ui("当前许可未开放本机管理，或资料库不可用。请用安装向导更新后重新连接。", "Local management is disabled or storage is unavailable. Run setup again and reconnect.");
      return;
    }
    connected = true;
    codingState = await manage("codingStatus").catch(() => null);
    const desktopLang = codingState?.ui_language;
    if (desktopLang === "auto" || desktopLang === "zh-CN" || desktopLang === "en") {
      const lastNative = localStorage.getItem("memory.ui.language.native");
      const shouldAdopt = lastNative === null
        ? (preference === null && desktopLang !== "auto")
        : desktopLang !== lastNative;
      localStorage.setItem("memory.ui.language.native", desktopLang);
      if (shouldAdopt && desktopLang !== language.value) {
        localStorage.setItem("memory.ui.language", desktopLang);
        await syncLanguageStorage(desktopLang);
        location.reload();
        return;
      }
    }
    renderCodingTools();
    lockState();
    display(continuousOn);
    $("scope").textContent = ui("自动整理", "Auto") + (data.automatic ? ui("已开启", " enabled") : ui("已关闭", " disabled")) + ui("　·　个人资料共享范围　", " · Profile sharing · ") + share();
    $("project").textContent = "· " + (data.project === "personal" ? ui("个人", "Personal") : data.project);
    show("profile");
  } catch {
    connected = false;
    geminiBound = null;
    pinned = null;
    scoped = false;
    codingState = null;
    renderCodingTools();
    lockState();
    display(continuousOn);
    $("binding").textContent = ui("无法核验绑定。", "Could not verify the account binding.");
    $("scope").textContent = ui("未连接", "Disconnected");
    $("connection").textContent = ui("请先运行 Memory 安装向导，并从指定目录加载扩展。", "Run Memory setup, then load the extension from the specified directory.");
  }
}
function show(tab) {
  if (tab !== "settings" && !data) {
    error(ui("尚未获得本机管理权限，请先连接安装向导配置的宿主。", "Connect to the local app configured by setup to enable management."));
    return;
  }
  const scrollBox = document.querySelector(".scroll");
  const detailBox = $("detail");
  if (page === "profile" || page === "history") {
    tabState[page] = {
      filter,
      containerFilter: page === "history" ? containerFilter : "",
      featureFilter: page === "history" ? featureFilter : "",
      query: $("search").value,
      selected,
      scroll: scrollBox ? scrollBox.scrollTop : 0,
      detailScroll: detailBox ? detailBox.scrollTop : 0,
      depth: rows.length,
    };
  }
  clearTimeout(timer);
  revision++;
  page = tab;
  rows = [];
  before = 0;
  historyFacets = {containers:[], features:[]};
  error();
  for (const el of document.querySelectorAll("[data-tab]")) {
    if (el.dataset.tab === page) el.setAttribute("aria-current","page");
    else el.removeAttribute("aria-current");
  }
  document.body.classList.toggle("closed",tab === "settings" && innerWidth <= 680);
  $("library").hidden = page === "settings";
  $("settings").hidden = page !== "settings";
  $("importHistory").hidden = page !== "history";
  $("items").replaceChildren();
  clearDetail();
  $("tools").replaceChildren();
  $("subtitle").textContent = "";
  $("heading").textContent = ui("授权设置", "Settings");
  $("detail").hidden = $("refresh").hidden = $("search").disabled = page === "settings";
  $("more").hidden = true;
  if (page === "settings") {
    $("search").value = "";
    renderFacetControls();
    renderStatusOverview();
    return;
  }
  const saved = tabState[page];
  selected = saved.selected;
  filter = saved.filter;
  containerFilter = page === "history" ? (saved.containerFilter || "") : "";
  featureFilter = page === "history" ? (saved.featureFilter || "") : "";
  $("search").value = saved.query;
  const profile = page === "profile";

  $("search").placeholder = profile ? ui("搜索记忆", "Search memories") : ui("搜索对话、项目、分支或内容", "Search conversations, projects, branches");
  $("add").hidden = !profile;
  renderFacetControls();
  const filters = profile ? {"":ui("全部", "All"),auto:ui("自动整理", "Auto"),manual:ui("手动添加", "Manual")} : {"":ui("全部", "All"),...sites};
  $("filters").replaceChildren(...Object.entries(filters).map(([value,label]) => {
    const el = button(label, () => {
      if (filter !== value || !value) containerFilter = featureFilter = "";
      filter = value;
      selected = null;
      refresh();
    });
    el.dataset.value = value;
    return el;
  }));
  // Revalidate access on every visit. Keep position, never a stale list of private titles.
  refresh(false, false, saved.scroll, saved.detailScroll, saved.depth);
}
for (const el of document.querySelectorAll("[data-tab]")) el.onclick = () => show(el.dataset.tab);
$("retry").onclick = connect;
function refreshCurrent() {
  return refresh(false, false, document.querySelector(".scroll").scrollTop, $("detail").scrollTop, rows.length);
}
$("refresh").onclick = refreshCurrent;
async function runImportHistory() {
  const control = $("importHistory");
  const settingsBtn = $("importHistorySettings");
  control.disabled = true;
  if (settingsBtn) settingsBtn.disabled = true;
  error();
  try {
    await manage("importHistory", {language:locale});
    if (page === "history") await refresh();
    else {
      codingState = await manage("codingStatus").catch(() => codingState);
      renderCodingTools();
    }
  } catch {
    error(ui("无法打开导入窗口。请更新或重新连接本机程序后重试。", "Could not open the importer. Update or reconnect the local app and try again."), runImportHistory);
  } finally {
    control.disabled = false;
    if (settingsBtn) settingsBtn.disabled = !data;
  }
}
$("importHistory").onclick = runImportHistory;
if ($("importHistorySettings")) $("importHistorySettings").onclick = runImportHistory;
if ($("instantSendToggle")) {
  chrome.storage?.local?.get?.("instantSend").then(s => {
    $("instantSendToggle").checked = s?.instantSend !== false;
  }).catch(() => {});
  $("instantSendToggle").onchange = async () => {
    await chrome.storage?.local?.set?.({instantSend: $("instantSendToggle").checked}).catch(() => {});
  };
}
if ($("containerFilter")) {
  $("containerFilter").onchange = () => {
    containerFilter = $("containerFilter").value;
    selected = null;
    refresh();
  };
}
if ($("featureFilter")) {
  $("featureFilter").onchange = () => {
    featureFilter = $("featureFilter").value;
    selected = null;
    refresh();
  };
}
$("more").onclick = () => refresh(true);
$("search").oninput = () => {
  revision++;
  clearTimeout(timer);
  timer = setTimeout(() => refresh(false, true), page === "profile" ? 0 : 250);
};
async function refresh(append=false, cached=false, restoreScroll=null, restoreDetailScroll=null, depth=0) {
  if (page === "settings") return;
  const attempt = ++revision;
  const prevSelected = selected;
  const query = $("search").value.trim().toLowerCase();
  error();
  $("more").hidden = true;
  for (const el of $("filters").children) el.setAttribute("aria-pressed", el.dataset.value === filter);
  try {
    if (page === "profile") {
      const result = (cached && !profileStale) ? data : await manage("list");
      if (attempt !== revision) return;
      data = result;
      profileStale = false;
      if (codingState?.stats && Array.isArray(data?.entries)) {
        codingState.stats.profiles = data.entries.length;
        renderStatusOverview();
      }
      rows = data.entries.filter(e => (!filter || e.automatic === (filter === "auto")) &&
        [e.name,e.value,...e.triggers].some(s => s.toLowerCase().includes(query)))
        .sort((a,b) => b.updated_at.localeCompare(a.updated_at));
      before = 0;
    } else {
      const req = {site:filter, query, before:append ? before : 0};
      if (containerFilter) req.container = containerFilter;
      if (featureFilter) req.feature = featureFilter;
      const next = append ? rows.slice() : [];
      let result;
      do {
        result = await manage("history", req);
        if (attempt !== revision) return;
        const entries = Array.isArray(result.entries) ? result.entries : [];
        next.push(...entries);
        req.before = entries.length ? result.before || 0 : 0;
      } while (!append && req.before && next.length < depth);
      rows = next;
      before = req.before;
      if (result.facets && typeof result.facets === "object") {
        historyFacets = result.facets;
      } else if (!append) {
        historyFacets = {containers: [], features: []};
      }
      renderFacetControls();
    }
    const lost = prevSelected && rows.length && !rows.some(r => (page === "profile" ? r.name : r.id) === prevSelected);
    render(lost ? null : restoreDetailScroll);
    if (lost && !append && !query) {
      error(ui("刚才查看的记录已删除或当前不可访问，已切换到列表第一条。",
        "The previously selected item is no longer available. Showing the first item instead."));
    }
    if (restoreScroll != null) {
      const scrollBox = document.querySelector(".scroll");
      if (scrollBox) scrollBox.scrollTop = restoreScroll;
    }
  } catch {
    if (attempt !== revision) return;
    rows = [];
    before = 0;
    render();
    error(ui("读取失败。请在授权设置中重新连接。", "Could not load records. Reconnect in Settings."), connect);
  }
}
$("toggle").onclick = () => document.body.classList.toggle("closed");
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k" && !document.querySelector("dialog[open]")) {
    e.preventDefault();
    if (page === "settings") show("profile");
    document.body.classList.remove("closed");
    $("search").focus();
  }
});
function group(date) {
  if (!date) return ui("未标日期", "Undated");
  const day = new Date(date), today = new Date();
  if (day.toDateString() === today.toDateString()) return ui("今天", "Today");
  today.setDate(today.getDate()-1);
  return day.toDateString() === today.toDateString() ? ui("昨天", "Yesterday") : ui("更早", "Earlier");
}
function render(restoreDetailScroll=null) {
  const profile = page === "profile";
  const key = row => profile ? row.name : row.id;
  const active = rows.find(row => key(row) === selected) || rows[0];
  selected = active && key(active);
  $("tools").replaceChildren();
  $("heading").textContent = profile ? ui("个人记忆", "Memories") : ui("对话记录", "Conversations");
  $("subtitle").textContent = "";
  $("more").hidden = !before;
  const list = $("items"), detail = $("detail");
  list.replaceChildren();
  clearDetail();
  if (!active) {
    const empty = !!($("search").value || filter || containerFilter || featureFilter);
    const title = empty ? ui("没有匹配的记录", "No matches") : profile ? ui("添加第一条记忆", "Add your first memory") : ui("还没有对话记录", "No conversations yet");
    const desc = empty ? ui("试试其他关键词或选择全部。", "Try other keywords or select All.") : profile ?
      ui("点击左侧加号，记下常用偏好。开启自动整理后，也能从新采集的用户原话中提取偏好。", "Select + to save a preference. When enabled, automatic organization also extracts preferences from your newly captured messages.") :
      ui("导入历史文件，或在已连接的平台完成一次问答。", "Import history or complete a conversation in a connected client.");
    detail.append(node("h1", title), node("p", desc, "value"));
    const mob = node("div", null, "mobile-empty");
    mob.append(node("strong", title), node("p", desc, "meta"));
    if (empty) {
      const clear = () => {
        $("search").value = filter = containerFilter = featureFilter = "";
        selected = null;
        refresh();
      };
      for (const host of [detail, mob]) host.append(button(ui("清除筛选", "Clear filters"), clear, "edit"));
    } else {
      mob.append(profile ? button(ui("新增记忆", "Add memory"), () => edit(null), "primary") :
        button(ui("导入历史", "Import history"), runImportHistory, "primary"));
      if (requiredSites.length && !pinned && !geminiBound) {
        for (const host of [detail, mob]) host.append(button(ui("连接网页账号", "Connect a web account"),
          () => { show("settings"); $("connectChatGPT")?.focus(); }, "edit"));
      }
    }
    list.append(mob);
    return;
  }
  let last;
  for (const row of rows) {
    const hasChatDate = Object.hasOwn(row, "chat_at");
    const label = profile ? group(row.updated_at) :
      hasChatDate ? (row.chat_at ? group(row.chat_at) : ui("原日期未知", "Date unknown")) : group(row.updated_at);
    if (last !== label) list.append(node("div", label, "group"));
    last = label;
    const el = button("", () => {
      selected = key(row);
      if (innerWidth <= 680) document.body.classList.add("closed");
      for (const other of list.querySelectorAll(".item")) other.setAttribute("aria-pressed", other === el);
      showDetail(row);
    }, "item");
    const symbol = profile ? ({"回复语言":"globe","操作系统":"screen","编程语言":"code","开发环境":"code","回复风格":"chat"})[row.name]
      : row.site === "gemini" ? "star" : "chat";
    el.title = profile ? row.value : sites[row.site] + " · " + row.title;
    if (profile) {
      el.append(icon(Object.hasOwn(paths,symbol) ? symbol : "layers"),
        node("span",(row.expired ? ui("已过期 · ", "Expired · ") : "") + row.name));
    } else {
      const box = node("div", null, "item-text");
      box.append(node("span", row.title, "item-title"));
      const subParts = [sites[row.site]];
      const cName = row.container_name || row.workspace || row.container_id;
      if (cName) {
        const prefix = row.container_type === "chatgpt_project" ? ui("项目:", "Project:") + " "
          : row.container_type === "gemini_gem" ? "Gem: "
          : row.container_type === "custom_gpt" ? "GPT: " : "";
        subParts.push(prefix + cName);
      }
      if (row.branch) subParts.push(row.branch);
      if (hasChatDate) {
        subParts.push(row.chat_at ? new Date(row.chat_at).toLocaleDateString(locale) : ui("原日期未知", "Date unknown"));
      }
      if (row.local_only) subParts.push(ui("仅本机", "Local only"));
      box.append(node("small", subParts.join(" · "), "item-sub"));
      el.append(icon(Object.hasOwn(paths,symbol) ? symbol : "layers"), box);
    }
    el.setAttribute("aria-pressed", row === active);
    list.append(el);
  }
  showDetail(active, restoreDetailScroll);
}
function showDetail(row, restoreDetailScroll=null) {
  const detail = $("detail"), profile = page === "profile";
  clearDetail();
  detail.scrollTop = 0;
  $("heading").textContent = profile ? ui("个人记忆", "Memories") : row.title;
  $("subtitle").textContent = profile ? (row.automatic ? ui("自动整理", "Auto") : ui("手动添加", "Manual")) : sites[row.site];
  $("tools").replaceChildren();
  if (!profile) {
    loadThread(row, revision, restoreDetailScroll);
    return;
  }
  $("tools").append(button(ui("编辑记忆", "Edit memory"), () => edit(row), "edit", "pen"),
    button(ui("忘记", "Forget"), () => remove(row), "", "trash"));
  detail.append(node("h1",row.name),node("p",row.value,"value"));
  if (row.quote) detail.append(node("h2",ui("来自你的原话", "Your original words")), node("blockquote",row.quote));
  detail.append(node("p",(row.source ? row.source + ui(" · 整理于 ", " · Extracted ") : ui("更新于 ", "Updated ")) +
    new Date(row.updated_at).toLocaleString(locale),"meta"), node("h2",ui("使用方式", "How it works")));
  function line(symbol,label,value) {
    const el = node("div",null,"line");
    el.append(icon(symbol), node("strong",label), node("span",value));
    detail.append(el);
    return el;
  }
  line("bolt",ui("触发条件", "Keywords"),row.triggers.join(ui("、", ", ")) || ui("始终可用", "Always available"));
  line("lock",ui("共享范围", "Shared with"),share()).append(button(ui("管理授权", "Settings"),()=>show("settings"),"link"));
  if (row.expires_at) line("refresh",ui("有效期", "Expiration"),(row.expired ? ui("已过期 · ", "Expired · ") : ui("截至 ", "Until ")) +
    new Date(row.expires_at*1000).toLocaleString(locale));
}
const saveOriginals = $("saveOriginals");
chrome.storage.local.get("saveOriginals").then(s => {
  saveOriginals.checked = s.saveOriginals === true;
  saveOriginals.disabled = false;
});
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.saveOriginals)
    saveOriginals.checked = changes.saveOriginals.newValue === true;
});
saveOriginals.onchange = async () => {
  saveOriginals.disabled = true;
  try {
    await chrome.storage.local.set({saveOriginals:saveOriginals.checked});
  } catch {
    saveOriginals.checked = !saveOriginals.checked;
    error(ui("保存设置失败，请重试。", "Could not save settings. Try again."));
  } finally { saveOriginals.disabled = false; }
};

const originalURLs = new Set();
const loaders = new WeakMap();
const visibleOriginals = new IntersectionObserver(entries => {
  for (const {target,isIntersecting} of entries) {
    if (!isIntersecting || !target.isConnected) continue;
    visibleOriginals.unobserve(target);
    loaders.get(target)?.();
    loaders.delete(target);
  }
}, {rootMargin:"300px"});
function clearDetail() {
  visibleOriginals.disconnect();
  for (const url of originalURLs) URL.revokeObjectURL(url);
  originalURLs.clear();
  $("detail").replaceChildren();
}

const suffixes = new Map([
  ["image/png",["png"]], ["image/jpeg",["jpg","jpeg"]], ["image/gif",["gif"]],
  ["image/webp",["webp"]], ["application/pdf",["pdf"]], ["text/plain",["txt"]], ["text/csv",["csv"]]
]);
function addOriginals(turn, message) {
  const images = message.originals.filter(file => file.mime.startsWith("image/"));
  const media = [...turn.querySelectorAll(".archive-media")];
  const previews = media.filter(el => el.dataset.mediaType === "img");
  let loadedImages = 0;
  for (const file of message.originals) {
    const {mime,digest,size} = file;
    const allowed = suffixes.get(mime);
    if (!allowed || !Number.isInteger(size) || size < 0 || size > 1048576) continue;
    const name = file.name.replace(/[\\/:*?"<>|\x00-\x1f\u202a-\u202e\u2066-\u2069]/g,"_").slice(0,150);
    const image = mime.startsWith("image/");
    const tile = node("div",name + ui(" · 正在读取原件…", " · Loading original…"),"original");
    const matching = media.filter(el => el.dataset.mediaType === (image ? "img" : "file") &&
      (el.dataset.mediaName === name || el.download === name ||
       (!image && el.dataset.mediaName === name.replace(/\.[^.]+$/, ""))));
    const old = matching.length === 1 ? matching[0] : null;
    turn.append(tile);
    loaders.set(tile,async () => {
      try {
        const bytes = new Uint8Array(size);
        let offset = 0;
        do {
          const result = await manage("original",{id:message.id,digest,offset});
          if (!tile.isConnected) return;
          const chunk = atob(result.data);
          if (!chunk.length && size) throw Error();
          bytes.set(Uint8Array.from(chunk,c => c.charCodeAt(0)),offset);
          offset += chunk.length;
          if (result.after !== (offset === size ? 0 : offset)) throw Error();
        } while (offset < size);
        const blob = new Blob([bytes],{type:mime});
        const url = URL.createObjectURL(blob);
        originalURLs.add(url);
        const link = node("a",ui("下载原件 · ", "Download original · ") + name);
        link.download = allowed.some(ext => name.toLowerCase().endsWith("." + ext)) ? name : name + "." + allowed[0];
        link.href = url;
        tile.replaceChildren(link);
        if (window.showSaveFilePicker) {
          const save = button(ui("另存为", "Save as"), async () => {
            save.disabled = true;
            try {
              const handle = await window.showSaveFilePicker({suggestedName:link.download});
              if (!tile.isConnected) return;
              const stream = await handle.createWritable();
              try {
                await stream.write(blob);
                await stream.close();
              } catch (e) {
                await stream.abort().catch(() => {});
                throw e;
              }
            } catch (e) {
              if (e.name !== "AbortError") error(ui("未能另存原件，请检查目标文件夹的写入权限。", "Could not save the file. Check folder permissions."));
            } finally { save.disabled = false; }
          }, "link");
          tile.append(save);
        }
        if (image) {
          const img = node("img");
          img.alt = name;
          img.loading = "lazy";
          img.src = url;
          tile.prepend(img);
          // Generic image labels can only be replaced as a complete set.
          if (++loadedImages === images.length && images.length === previews.length)
            for (const preview of previews) preview.remove();
        }
        old?.remove();
      } catch { tile.textContent = name + ui(" · 原件不可用，请刷新会话。", " · Original unavailable. Refresh the conversation."); }
    });
    visibleOriginals.observe(tile);
  }
}
function classifyStep(text) {
  const raw = String(text || "");
  if (raw.startsWith("[thinking]")) return {kind: "thinking", clean: raw.replace(/^\[thinking\]\s*/, "")};
  if (raw.startsWith("[commentary]")) return {kind: "commentary", clean: raw.replace(/^\[commentary\]\s*/, "")};
  return {kind: "activity", clean: raw};
}
async function loadThread(row, attempt, restoreDetailScroll=null) {
  const detail = $("detail");
  const current = () => revision === attempt && selected === row.id && detail.contains(status);
  const status = node("p",ui("正在读取会话…", "Loading conversation…"),"stamp");
  detail.append(status);
  let after = 0, pending, hit, lastNote = null, ready = false, threadMeta = null;
  const loaded = [];
  const turns = new Map();
  const stepCounts = {thinking: 0, commentary: 0, activity: 0};
  const mergedMeta = () => ({...row, ...(threadMeta || {})});
  function buildHandoff() {
    const meta = mergedMeta();
    // Keep local paths, opaque account identifiers and original links in the viewer.
    const label = meta.container_name || meta.workspace || "";
    const cLabel = label && !/[\\/]/.test(label) ? containerLabel({...meta, container_name: label}) : "";
    const contextParts = [];
    if (meta.branch) contextParts.push(ui("分支：", "Branch: ") + meta.branch);
    if (meta.model) contextParts.push(ui("模型：", "Model: ") + meta.model);
    if (Array.isArray(meta.features) && meta.features.length) {
      contextParts.push(ui("特性：", "Features: ") + meta.features.map(featureLabel).join(", "));
    }
    const header = [
      ui("以下是来自 ", "Context from ") + sites[row.site] + (cLabel ? " · " + cLabel : "") + ui(" 的历史对话，仅作参考依据：", " (reference evidence only):"),
      ui("主题：", "Topic: ") + row.title,
      contextParts.length ? contextParts.join(" · ") : "",
      row.chat_at ? ui("时间：", "Date: ") + new Date(row.chat_at).toLocaleString(locale) : "",
    ].filter(Boolean);
    const dialogue = loaded.filter(m => m.role !== "tool" && !m.local_note);
    const notes = loaded.filter(m => m.local_note);
    const picked = [];
    const seenIds = new Set();
    let shortened = false;
    const pushMsg = (m, prefix = "") => {
      if (!m || seenIds.has(m.id)) return;
      seenIds.add(m.id);
      const limit = 1000;
      const body = m.text || "";
      if (body.length > limit) shortened = true;
      const speaker = m.local_note ? ui("本地更正：", "Local correction: ")
        : m.role === "user" ? ui("用户：", "User: ") : ui("助手：", "Assistant: ");
      picked.push(prefix + speaker + (body.length > limit ? body.slice(0, limit) + "…" : body));
    };
    const match = notes.find(n => n.id === row.match)?.anchor || row.match;
    const matchIdx = match ? dialogue.findIndex(m => m.id === match) : -1;
    const tailStart = Math.max(0, dialogue.length - 6);
    if (matchIdx >= 0 && matchIdx < tailStart) {
      const isReply = dialogue[matchIdx].role === "assistant";
      if (isReply && dialogue[matchIdx-1]?.role === "user") pushMsg(dialogue[matchIdx-1]);
      pushMsg(dialogue[matchIdx], ui("[命中段落] ", "[Matched] "));
      if (!isReply && dialogue[matchIdx+1]?.role === "assistant") pushMsg(dialogue[matchIdx+1]);
    }
    for (const m of dialogue.slice(tailStart)) pushMsg(m);
    for (const n of notes) pushMsg(n);
    const count = picked.length - notes.length;
    const rangeNote = ui(
      `共选取 ${count}/${dialogue.length} 条对话${notes.length ? `和 ${notes.length} 条本地更正` : ""}。${shortened ? "有长消息仅保留开头，请核对结论。" : ""}`,
      `Selected ${count} of ${dialogue.length} messages${notes.length ? ` and ${notes.length} local correction(s)` : ""}.${shortened ? " Long messages were shortened. Check the conclusions." : ""}`
    );
    const stepNotes = [];
    if (stepCounts.thinking) stepNotes.push(ui(`${stepCounts.thinking} 条思考摘要`, `${stepCounts.thinking} thinking summary(ies)`));
    if (stepCounts.commentary) stepNotes.push(ui(`${stepCounts.commentary} 条过程说明`, `${stepCounts.commentary} progress note(s)`));
    if (stepCounts.activity) stepNotes.push(ui(`${stepCounts.activity} 条操作记录`, `${stepCounts.activity} tool step(s)`));
    const stepNote = stepNotes.length
      ? ui(`包含 ${stepNotes.join("、")}（可在 Memory 中查看）`, `Includes ${stepNotes.join(", ")} (viewable in Memory)`)
      : "";
    return {
      text: [...header, rangeNote, stepNote].filter(Boolean).join("\n") + "\n\n" + picked.join("\n\n"),
      rangeNote,
    };
  }
  const copyBtn = button(ui("复制交接", "Copy handoff"), () => {
    if (!ready || !current()) return;
    const built = buildHandoff();
    const dialog = $("handoff"), text = $("handoffText"), copy = $("handoffCopy");
    $("handoffScope").textContent = built.rangeNote;
    $("handoffError").textContent = "";
    text.value = built.text;
    text.oninput = () => { copy.disabled = !text.value.trim(); };
    text.oninput();
    $("handoffCancel").onclick = () => dialog.close();
    dialog.onclose = () => {
      text.value = "";
      copy.onclick = null;
    };
    copy.onclick = async () => {
      if (!current() || !text.value.trim()) return;
      copy.disabled = true;
      try {
        await navigator.clipboard.writeText(text.value);
        dialog.close();
        copyBtn.textContent = ui("已复制", "Copied");
        setTimeout(() => { if (copyBtn.isConnected) copyBtn.textContent = ui("复制交接", "Copy handoff"); }, 2200);
      } catch {
        $("handoffError").textContent = ui("无法写入剪贴板，已选中文本，请手动复制。", "Clipboard unavailable. Copy the selected text manually.");
        text.select();
        copy.disabled = false;
      }
    };
    dialog.showModal();
  }, "edit");
  copyBtn.disabled = true;
  const correctBtn = button(ui("记录更正", "Add correction"), () => openCorrection(row), "edit", "pen");
  correctBtn.disabled = true;
  $("tools").replaceChildren(correctBtn, copyBtn);
  function append(message) {
    loaded.push(message);
    const turn = node("section",null,"turn " + message.role + (message.local_note ? " local-note" : ""));
    const body = node("div",null,"body");
    turns.set(message.id, turn);
    if (message.local_note) {
      const badge = node("div", null, "note-badge");
      badge.append(node("span", ui("我的本地备注", "My local note")));
      if (message.timestamp) badge.append(node("small", new Date(message.timestamp).toLocaleString(locale)));
      const original = turns.get(message.anchor);
      if (original) {
        const jump = target => {
          target.tabIndex = -1;
          target.focus({preventScroll:true});
          target.scrollIntoView({block:"center"});
        };
        badge.append(button(ui("查看原话", "View original"), () => jump(original), "link"));
        // Keep the original intact. Only the newest correction needs a shortcut here.
        original.querySelector(".see-note")?.remove();
        original.append(button(ui("查看最新更正", "See latest correction"), () => jump(turn), "link see-note"));
      }
      turn.append(badge);
      lastNote = turn;
    } else if (message.role === "assistant") {
      const name = node("strong",sites[row.site]);
      name.prepend(icon(row.site === "gemini" ? "star" : "chat",22));
      turn.append(name);
    }
    if (message.role === "tool") {
      const step = classifyStep(message.text);
      stepCounts[step.kind]++;
      turn.dataset.stepKind = step.kind;
      const cls = step.kind === "thinking" ? "tool-step thinking-step"
        : step.kind === "commentary" ? "tool-step commentary-step" : "tool-step";
      const label = step.kind === "thinking" ? ui("思考摘要 · ", "Thinking · ")
        : step.kind === "commentary" ? ui("过程说明 · ", "Progress note · ")
        : ui("操作记录 · ", "Activity · ");
      const details = node("details", null, cls);
      const firstLine = step.clean.split("\n")[0].slice(0, 96);
      const summary = node("summary", label + firstLine);
      const pre = node("pre", step.clean, "plain");
      details.append(summary, pre);
      body.append(details);
    } else if (!message.rich || !renderMemoryRich(body,message.rich,ui)) {
      body.classList.add("plain");
      body.textContent = message.text;
    }
    const actions = node("div", null, "turn-actions");
    const saveFact = button("", () => {
      const sel = window.getSelection();
      const picked = sel && turn.contains(sel.anchorNode) ? sel.toString().trim() : "";
      const sourceText = picked || (message.role === "tool" ? classifyStep(message.text).clean : (message.text || ""));
      const normalized = sourceText.replace(/\s+/g, " ").trim();
      const text = normalized.slice(0, 160);
      const hint = normalized.length > 160
        ? ui("原消息较长，已截取前 160 字；如需保留末尾结论，可先选中原句再点存为记忆或直接修改下方内容。",
             "Long message truncated to 160 chars. Highlight a specific sentence first or edit the text below to keep key details.")
        : "";
      edit(null, text, hint);
    }, "turn-btn", "plus");
    saveFact.title = ui("存为个人记忆", "Save as memory");
    saveFact.setAttribute("aria-label", saveFact.title);
    const revoke = button("",()=>remove(message),"turn-btn revoke","trash");
    revoke.title = ui("撤销消息", "Revoke message");
    revoke.setAttribute("aria-label",revoke.title);
    actions.append(saveFact);
    if (!message.local_note && (message.role === "user" || message.role === "assistant")) {
      const correct = button("", () => openCorrection(row, message), "turn-btn", "pen");
      correct.title = ui("更正这条消息", "Correct this message");
      correct.setAttribute("aria-label", correct.title);
      actions.append(correct);
    }
    actions.append(revoke);
    turn.append(body, actions);
    if (message.originals?.length) addOriginals(turn,message);
    if (message.id === row.match) {
      turn.classList.add("match");
      hit = turn;
    }
    detail.append(turn);
  }
  try {
    do {
      const result = await manage("thread",{id:row.id,after});
      if (!current()) return;
      if (result.meta && typeof result.meta === "object") threadMeta = result.meta;
      for (const message of result.entries) {
        if (pending?.id === message.id) pending.text += message.text;
        else {
          if (pending) append(pending);
          pending = message;
        }
      }
      after = result.after;
    } while (after);
    if (pending) append(pending);
    ready = loaded.some(m => m.role !== "tool" && m.text?.trim());
    copyBtn.disabled = !ready;
    correctBtn.disabled = !loaded.some(m => m.role !== "tool" && !m.local_note);
    status.textContent = loaded.length ? [
      Object.hasOwn(row, "chat_at") ? (row.chat_at ? new Date(row.chat_at).toLocaleString(locale) : ui("原日期未知", "Original date unknown")) : null,
      row.updated_at && new Date(row.updated_at).toLocaleString(locale) + ui(" 入库", " · Archived"),
      row.count + ui(" 条消息", row.count === 1 ? " message" : " messages"),
      row.notes ? ui(`${row.notes} 条本地备注`, `${row.notes} local note(s)`) : null,
      row.local_only ? ui("未绑定 · 仅本机核对", "Unbound · Local only") : null,
    ].filter(Boolean).join("　·　") : ui("会话已不可用，请刷新列表。", "Conversation unavailable. Refresh the list.");
    let anchorEl = status;
    const meta = mergedMeta();
    const strip = node("div", null, "detail-meta-strip");
    const cLabel = containerLabel(meta);
    if (cLabel) strip.append(node("span", cLabel, "meta-chip"));
    if (meta.workspace_path && meta.workspace_path !== (meta.container_name || meta.workspace)) {
      strip.append(node("span", ui("路径：", "Path: ") + meta.workspace_path, "meta-chip"));
    }
    if (meta.branch) strip.append(node("span", ui("分支：", "Branch: ") + meta.branch, "meta-chip"));
    if (meta.model) strip.append(node("span", ui("模型：", "Model: ") + meta.model, "meta-chip"));
    if (Array.isArray(meta.features)) {
      for (const feat of meta.features) {
        strip.append(node("span", featureLabel(feat), "meta-chip feat"));
      }
    }
    if (typeof meta.source_url === "string" && /^https:\/\//i.test(meta.source_url)) {
      const link = node("a", ui("打开原对话", "Open original"), "meta-link");
      link.href = meta.source_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      strip.append(link);
    }
    if (strip.childElementCount) {
      anchorEl.after(strip);
      anchorEl = strip;
    }
    if (stepCounts.thinking || stepCounts.commentary || stepCounts.activity) {
      const bar = node("div", null, "thread-filters");
      const addToggle = (kind, label, count) => {
        if (!count) return;
        const wrap = node("label");
        const box = node("input");
        box.type = "checkbox";
        box.checked = true;
        box.onchange = () => {
          for (const el of detail.querySelectorAll(`.turn.tool[data-step-kind="${kind}"]`)) {
            el.hidden = !box.checked;
          }
        };
        wrap.append(box, node("span", `${label} (${count})`));
        bar.append(wrap);
      };
      addToggle("thinking", ui("思考摘要", "Thinking"), stepCounts.thinking);
      addToggle("commentary", ui("过程说明", "Progress"), stepCounts.commentary);
      addToggle("activity", ui("操作记录", "Activity"), stepCounts.activity);
      anchorEl.after(bar);
    }
    if (restoreDetailScroll === "bottom" && lastNote) {
      lastNote.scrollIntoView({block:"center"});
    } else if (typeof restoreDetailScroll === "number" && restoreDetailScroll > 0) {
      detail.scrollTop = restoreDetailScroll;
    } else {
      hit?.scrollIntoView({block:"center"});
    }
  } catch {
    if (current()) {
      ready = false;
      copyBtn.disabled = true;
      status.textContent = ui("会话读取中断，请刷新重试。", "Loading interrupted. Refresh to try again.");
      status.append(button(ui("重试", "Retry"), () => showDetail(row), "link stamp-retry"));
    }
  }
}
let editing;
function edit(row, prefill="", hint="") {
  editing = row;
  $("editorTitle").textContent = row ? ui("编辑记忆", "Edit memory") : ui("新增记忆", "Add memory");
  $("name").value = row?.name || "";
  $("name").readOnly = !!row;
  $("value").value = row?.value || prefill || "";
  $("triggers").value = row?.triggers.join(ui("，", ", ")) || "";
  $("days").value = row?.expires_at ? Math.max(1, Math.ceil((row.expires_at - Date.now()/1000)/86400)) : "";
  $("formError").textContent = "";
  if ($("formHint")) {
    $("formHint").textContent = hint;
    $("formHint").hidden = !hint;
  }
  if (innerWidth <= 680) document.body.classList.add("closed");
  $("editor").showModal();
  $(row ? "value" : "name").focus();
}
$("add").onclick = () => edit(null);
$("cancel").onclick = () => $("editor").close();
$("form").onsubmit = async e => {
  e.preventDefault();
  const name = $("name").value.trim();
  const triggers = $("triggers").value.split(/[,，、]/).map(t=>t.trim()).filter(Boolean);
  $("save").disabled = true;
  try {
    await manage("save",{name,value:$("value").value.trim(),triggers,
      days:Number($("days").value) || null,revision:editing?.updated_at ?? null});
    $("editor").close();
    if (page === "profile") {
      selected = name;
      filter = $("search").value = "";
      await refresh();
    } else {
      data = await manage("list");
      if (codingState?.stats && Array.isArray(data?.entries)) {
        codingState.stats.profiles = data.entries.length;
        renderStatusOverview();
      }
    }
  } catch {
    $("formError").textContent = ui("未能保存。请检查名称是否重复、内容与触发词是否有效，或刷新后重新编辑。", "Could not save. Check for duplicate names or invalid text and keywords, or refresh and try again.");
  } finally { $("save").disabled = false; }
};
$("keep").onclick = () => $("confirm").close();
let correctingRow = null, correctingAnchor = null;
function openCorrection(row, anchor=null) {
  correctingRow = row;
  correctingAnchor = anchor?.id || null;
  $("correctAnchor").hidden = !anchor;
  $("correctAnchor").textContent = anchor ? anchor.text.slice(0, 180) + (anchor.text.length > 180 ? "…" : "") : "";
  $("correctHint").textContent = anchor
    ? ui("更正会关联到这条原话。原文不变，下次找回这段内容时会一起核对。", "This correction will stay linked to the original message without changing the conversation.")
    : ui("这条备注会保存在会话末尾。要更正某条原话，请点击那条消息旁的铅笔。", "This note goes at the end of the conversation. Use the pencil beside a message to correct that specific statement.");
  $("correctText").value = "";
  $("correctError").textContent = "";
  $("correctDialog").showModal();
  $("correctText").focus();
}
$("correctCancel").onclick = () => $("correctDialog").close();
$("correctForm").onsubmit = async e => {
  e.preventDefault();
  if (!correctingRow) return;
  const text = $("correctText").value.trim();
  if (!text) return;
  $("correctSave").disabled = true;
  $("correctError").textContent = "";
  try {
    await manage("correct", {id:correctingRow.id, text, ...(correctingAnchor ? {anchor:correctingAnchor} : {})});
    $("correctDialog").close();
    correctingRow.notes = (correctingRow.notes || 0) + 1;
    showDetail(correctingRow, "bottom");
  } catch {
    $("correctError").textContent = ui("未能保存更正，请刷新后重试。", "Could not save correction. Refresh and try again.");
  } finally {
    $("correctSave").disabled = false;
  }
};
function remove(row) {
  const profile = page === "profile";
  $("remove").textContent = ui("确认删除", "Confirm deletion");
  $("confirmTitle").textContent = profile ? ui("忘记“", "Forget “") + row.name + ui("”？", "”?") : ui("撤销这条本地消息？", "Revoke this local message?");
  $("consequence").textContent = profile ?
    ui("这条偏好将停止使用。原始对话仍可被检索，已经发送的内容无法收回。", "This preference will no longer be used. The original conversation remains searchable. Messages already sent cannot be withdrawn.") :
    ui("这条本地消息、关联的原件及仍由它生成的自动记忆会被删除。其他消息使用的副本仍会保留。操作无法撤销，不会删除平台上的对话。", "This deletes the local message, linked originals and automatic memories still derived from it. Copies used by other messages remain. You cannot undo this. The conversation on the platform is unaffected.");
  $("remove").onclick = async () => {
    $("remove").disabled = true;
    try {
      if (profile) await manage("forget",{name:row.name,revision:row.updated_at});
      else {
        await manage("revoke",{id:row.id});
        profileStale = true;
      }
      $("confirm").close();
      await refreshCurrent();
    } catch {
      $("confirm").close();
      error(ui("未能删除。请刷新列表并核对最新内容。", "Could not delete. Refresh and check the latest content."));
    } finally { $("remove").disabled = false; }
  };
  $("confirm").showModal();
}
addEventListener("focus", () => {
  if (data && page === "profile" && !document.querySelector("dialog[open]")) refresh();
});
connect();

const {test} = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(__dirname + "/extension/worker.js", "utf8");
const url = "https://chatgpt.com/c/demo";

function setup(extra = {}) {
  function signal() {
    return {addListener(fn) { this.emit = fn; }};
  }
  function port() {
    return {onMessage: signal(), onDisconnect: signal(), messages: [],
      postMessage(msg) { this.messages.push(msg); }, disconnect() { this.closed = true; }};
  }
  const tab = {id: 9, url, ...extra};
  const page = Object.assign(port(), {name: "web-archive", sender: {tab, frameId: 0, url: tab.url}});
  const host = port();
  const badges = [];
  const chrome = {
    storage: {local: {async get() { return {}; }}, onChanged: signal()},
    permissions: {onRemoved: signal()},
    commands: {onCommand: signal()},
    tabs: {onUpdated: signal()},
    action: {onClicked: signal(), async setBadgeText({text}) { badges.push(text); }},
    scripting: {executeScript() { chrome.runtime.onConnect.emit(page); }},
    runtime: {async sendNativeMessage() { return {status:"stopped"}; },
      onStartup: signal(), onInstalled: signal(), onMessage: signal(), onConnect: signal(), connectNative(name) {
      assert.equal(name, "org.memory.archive");
      return host;
    }}
  };
  vm.runInNewContext(source, {chrome, URL, setTimeout, clearTimeout});
  return {page, host, badges, chrome, click: () => chrome.action.onClicked.emit(tab),
    recall: () => chrome.commands.onCommand.emit("recall-draft", tab)};
}

test("new continuous installations open the manager from the toolbar before activation", async () => {
  const {chrome, click, host} = setup();
  let opened = false;
  chrome.runtime.sendNativeMessage = async (name, data) => {
    assert.equal(data.op, "binding");
    return {status:"binding"};
  };
  chrome.runtime.openOptionsPage = () => { opened = true; };
  await click();
  assert.ok(opened);
  assert.equal(host.messages.length, 0);
});

test("automatic requests require the exact top-level non-private sender", async () => {
  const {chrome, page, badges} = setup();
  const calls = [];
  chrome.runtime.sendNativeMessage = async (name, data) => {
    calls.push(data);
    return {status:"armed", expires:2000000000};
  };
  const request = {url, auto:true};
  for (const wrong of [{frameId: 2}, {url: url+"x"}, {tab:{url, incognito:true}}]) {
    chrome.runtime.onMessage.emit(request, {...page.sender, ...wrong}, () => assert.fail());
  }
  chrome.runtime.onMessage.emit({...request, url:url+"x"}, page.sender, () => assert.fail());
  assert.equal(calls.length, 0);
  const result = await new Promise(resolve => {
    assert.equal(chrome.runtime.onMessage.emit(request, page.sender, resolve), true);
  });
  assert.equal(result.status, "armed");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].auto, true);
  assert.equal(badges.at(-1), "AUTO");
});

test("managed SPA verifies the exact live document and stops when paused", async () => {
  const {chrome, page, host} = setup();
  page.name = "continuous-archive";
  page.sender.url = "https://chatgpt.com/";
  page.sender.documentId = "doc";
  chrome.storage.local.get = async () => ({continuous:true});
  let live = url + "2";
  chrome.scripting.executeScript = async spec => {
    assert.equal(spec.target.documentIds[0], "doc");
    return [{result:live}];
  };
  await chrome.runtime.onConnect.emit(page);
  assert.ok(page.closed);
  assert.equal(host.messages.length, 0);
  live = url;
  await chrome.runtime.onConnect.emit({...page, closed:false});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(host.messages[0].url, url);
  assert.equal(host.messages[0].continuous, true);
  chrome.tabs.onUpdated.emit(9, {status:"loading"}, {id:9,url});
  assert.ok(!host.closed, "a repeat loading event must keep the same continuous page connected");
  chrome.storage.onChanged.emit({continuous:{newValue:false}}, "local");
  assert.ok(host.closed);
});

test("automatic drafts share a serialized port and pause discards queued work", async () => {
  const {chrome, page} = setup();
  chrome.storage.local.get = async () => ({continuous:true});
  const sent = [];
  let opens = 0;
  const {EventEmitter} = require("node:events");
  const replies = new EventEmitter();
  chrome.runtime.connectNative = () => {
    opens++;
    const event = name => ({
      addListener: fn => replies.on(name, fn),
      removeListener: fn => replies.off(name, fn)
    });
    return {onMessage:event("reply"), onDisconnect:event("close"),
      postMessage:r => sent.push(r.draft), disconnect:() => replies.emit("close")};
  };
  const send = draft => new Promise(resolve => chrome.runtime.onMessage.emit(
    {url,auto:true,continuous:true,draft},page.sender,resolve));
  const a = send("a"), b = send("b"), c = send("c");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, ["a"]);
  replies.emit("reply", {status:"empty"});
  assert.equal((await a).status, "empty");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, ["a","b"]);
  assert.equal(opens,1);
  chrome.storage.onChanged.emit({continuous:{newValue:false}}, "local");
  assert.equal((await b).status,"stopped");
  assert.equal((await c).status,"stopped");
  assert.equal(sent.length,2);
});

test("queued draft from another tab is discarded when its account or private state changes", async () => {
  const {chrome, page} = setup();
  chrome.storage.local.get = async () => ({continuous:true});
  const tabA = {id: 11, url};
  const tabB = {id: 12, url};
  const senderA = {tab: tabA, frameId: 0, url, documentId: "docA"};
  const senderB = {tab: tabB, frameId: 0, url, documentId: "docB"};
  const proofs = {docA: {digest: "scope:aaa"}, docB: {digest: "scope:bbb"}};
  chrome.scripting.executeScript = async spec => {
    const id = spec.target.documentIds[0];
    return [{result: proofs[id]}];
  };
  const sent = [];
  const {EventEmitter} = require("node:events");
  const replies = new EventEmitter();
  chrome.runtime.connectNative = () => {
    const event = name => ({
      addListener: fn => replies.on(name, fn),
      removeListener: fn => replies.off(name, fn)
    });
    return {onMessage:event("reply"), onDisconnect:event("close"),
      postMessage:r => sent.push(r.draft), disconnect:() => replies.emit("close")};
  };
  const reqA = new Promise(resolve => chrome.runtime.onMessage.emit(
    {url, auto:true, continuous:true, digest:"scope:aaa", draft:"from A"}, senderA, resolve));
  const reqB = new Promise(resolve => chrome.runtime.onMessage.emit(
    {url, auto:true, continuous:true, digest:"scope:bbb", draft:"from B"}, senderB, resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, ["from A"]);
  // While A is in flight, tab B enters private mode (proof becomes false).
  proofs.docB = false;
  replies.emit("reply", {status:"empty"});
  assert.equal((await reqA).status, "empty");
  assert.equal((await reqB).status, "stopped");
  assert.deepEqual(sent, ["from A"]);
  chrome.storage.onChanged.emit({continuous:{newValue:false}}, "local");
});

test("managed replies and archive data stay pinned to the original document URL and account", async () => {
  const {chrome, page, host, recall, badges} = setup();
  page.sender.documentId = "doc";
  page.name = "continuous-archive";
  chrome.storage.local.get = async () => ({continuous:true});
  let digest = "scope:personal", live = url, previews = 0;
  chrome.scripting.executeScript = async spec => {
    if (spec.files) return [{documentId:"doc"}];
    if (spec.func.toString().includes("memoryAccount")) {
      const result = vm.runInNewContext("(" + spec.func.toString() + ")(...args)", {
        location:{href:live}, args:spec.args || [], memoryAccount:() => ({digest})
      });
      return [{result}];
    }
    if (spec.args[1] !== null) previews++;
    return [{result:"question"}];
  };
  await chrome.runtime.onConnect.emit(page);
  await new Promise(r => setImmediate(r));
  assert.equal(host.messages.length, 1);
  live = "https://chatgpt.com/g/g-p-other/c/other";
  await page.onMessage.emit({url, messages:[{text:"old"}]});
  assert.equal(host.messages.length, 1);
  assert.equal(page.closed, true);
  live = url;
  chrome.runtime.sendNativeMessage = async () => {
    digest = "scope:edu";
    return {status:"draft", text:"[CTX_INJECT fixture] question", expires:2147483647};
  };
  await recall();
  assert.equal(previews, 0);
  assert.equal(badges.at(-1), "LOCK");
});

test("continuous mode accepts Gemini ?pageId=none and ChatGPT ?model= while blocking ?temporary-chat", async () => {
  const gemUrl = "https://gemini.google.com/u/1/app/5fa567eafa183912?pageId=none";
  const {chrome, page} = setup({url: gemUrl});
  chrome.storage.local.get = async () => ({continuous:true});
  const calls = [];
  chrome.runtime.sendNativeMessage = async (_name, data) => {
    calls.push(data);
    return {status:"armed", expires:2000000000};
  };
  const reply = await new Promise(resolve => {
    assert.equal(chrome.runtime.onMessage.emit(
      {url: gemUrl, auto:true, continuous:true, digest:"a".repeat(64)},
      page.sender, resolve), true);
  });
  assert.equal(reply.status, "armed");
  assert.equal(calls[0].url, "https://gemini.google.com/u/1/app/5fa567eafa183912");

  // Temporary ChatGPT chats MUST remain rejected.
  const tempUrl = "https://chatgpt.com/?temporary-chat=true";
  const temp = setup({url: tempUrl});
  temp.chrome.storage.local.get = async () => ({continuous:true});
  const accepted = temp.chrome.runtime.onMessage.emit(
    {url: tempUrl, auto:true, continuous:true}, temp.page.sender, () => assert.fail());
  assert.equal(accepted, undefined);
});

test("warm slices never carry drafts and retry an empty result only for unchanged input", async () => {
  const script = fs.readFileSync(__dirname + "/extension/auto.js", "utf8");
  for (const edited of [false,true]) {
    const events = {}, timers = [], sent = [];
    const field = {matches:()=>true, isConnected:true};
    let finishWarm, text = "original question";
    const ctx = {
      AbortController, location:{href:url}, memoryManaged:true,
      memoryAccount:()=>({digest:"proof"}), memoryComposer:()=>text,
      document:{activeElement:field,visibilityState:"visible",hasFocus:()=>true},
      addEventListener:(type,fn) => {events[type]=fn;},
      setInterval(){},clearInterval(){},clearTimeout(){},
      setTimeout(fn,delay) { timers.push({fn,delay}); },
      chrome:{runtime:{async sendMessage(data) {
        sent.push(data);
        if (data.warm) return new Promise(resolve => { finishWarm=resolve; });
        if (data.draft) return {status:"empty"};
        return {status:"armed",warm:true,expires:2147483647};
      }}}
    };
    vm.runInNewContext(script,ctx);
    await ctx.startMemoryRecall(true);
    assert.equal(sent[1].warm,true);
    assert.equal(sent[1].draft,undefined);
    events.input({isTrusted:true,target:field});
    const timer=timers.shift();
    assert.equal(timer.delay,650);
    await timer.fn();
    if (edited) text="different question";
    finishWarm({status:"warm",more:false});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(sent.filter(m=>m.draft).length,edited ? 1 : 2);
    ctx.stopMemoryRecall();
  }
});

test("draft action pins one document and checks the native reply before writing", async () => {
  for (const status of ["empty", "stopped", "draft"]) {
    const {chrome, recall, badges} = setup();
    const calls = [];
    chrome.scripting.executeScript = async spec => {
      if (spec.files) return [{documentId: "one"}];
      assert.equal(spec.target.documentIds[0], "one");
      calls.push(spec.args);
      return [{result: spec.args[1] === null ? "question" : true}];
    };
    chrome.runtime.sendNativeMessage = async (name, data) => {
      assert.equal(name, "org.memory.archive");
      assert.equal(data.url, url);
      assert.equal(data.draft, "question");
      return {status, text: "[CTX_INJECT memory.client/1] question", expires: 2000000000};
    };
    await recall();
    assert.equal(badges.at(-1), {empty:"NONE", stopped:"ERR", draft:"ADD"}[status]);
    assert.equal(calls.length, status === "draft" ? 2 : 1);
    if (calls.length === 2) assert.equal(calls[1][1], "question");
  }
});

test("handshake, relay, skip badge and explicit stop", async () => {
  const {page, host, click, badges} = setup();
  await click();
  assert.equal(host.messages.length, 1);
  assert.equal(host.messages[0].url, url);
  host.onMessage.emit({status:"ready"});
  page.onMessage.emit({url, status:"waiting"});
  assert.equal(host.messages.length, 1);
  page.onMessage.emit({url, title:"demo", messages:[]});
  assert.equal(host.messages.length, 2);
  host.onMessage.emit({status:"saved", revoked:1});
  assert.equal(badges.at(-1), "SKIP");
  await click();
  assert.ok(host.closed && page.closed);
  assert.equal(badges.at(-1), "");
});

test("incognito, foreign URLs and subframes cannot start a host", async () => {
  for (const extra of [{incognito:true}, {url:url+"?x"}, {url:"https://example.org/c/demo"}]) {
    const {click, host, badges} = setup(extra);
    await click();
    assert.equal(host.messages.length, 0);
    assert.equal(badges.at(-1), "NO");
  }
  const {page, chrome, host} = setup();
  page.sender.frameId = 3;
  chrome.runtime.onConnect.emit(page);
  assert.equal(host.messages.length, 0);
  assert.ok(page.closed);
});

test("native failure, page change and stale URL close both ports", async () => {
  for (const trigger of [
    x => x.host.onDisconnect.emit(),
    x => x.chrome.tabs.onUpdated.emit(9, {url:url+"2"}),
    x => x.page.onMessage.emit({url:url+"2"}),
    x => x.host.onMessage.emit({status:"stopped"})
  ]) {
    const x = setup();
    await x.click();
    trigger(x);
    assert.ok(x.page.closed && x.host.closed);
    assert.equal(x.host.messages.length, 1);
  }
});

test("rejections display only fixed badges and disconnect", async () => {
  for (const [reason, label] of [["short","OLD"], ["conflict","DIFF"], ["missing","BASE"], ["other","ERR"]]) {
    const x = setup();
    await x.click();
    x.host.onMessage.emit({status:"stopped", reason});
    assert.equal(x.badges.at(-1), label);
    assert.ok(x.page.closed && x.host.closed);
  }
});

test("dismissed draft stays quiet across edits until cleared", async () => {
  const script = fs.readFileSync(__dirname + "/extension/auto.js", "utf8");
  const events = {}, timers = [], sent = [];
  const field = {matches:()=>true, isConnected:true};
  let text = "海棠计划的主题色是什么";
  const ctx = {
    AbortController, location:{href:url}, memoryManaged:true,
    memoryAccount:()=>({digest:"proof"}), memoryComposer:()=>text,
    document:{activeElement:field,visibilityState:"visible",hasFocus:()=>true},
    addEventListener:(type,fn) => {events[type]=fn;},
    setInterval(){},clearInterval(){},clearTimeout(){},
    setTimeout(fn,delay) { timers.push({fn,delay}); return timers.length; },
    chrome:{runtime:{async sendMessage(data) {
      sent.push(data);
      if (data.draft) return {status:"draft", expires:2147483647,
        text:"[CTX_INJECT memory.client/1]\n{}\n\nCurrent user request:\n" + data.draft};
      return {status:"armed", expires:2147483647};
    }}}
  };
  vm.runInNewContext(script, ctx);
  await ctx.startMemoryRecall(true);
  events.input({isTrusted:true, target:field});
  await timers.shift().fn();
  assert.equal(sent.filter(m => m.draft).length, 1);

  // User clicks "本次不用", then appends a period and edits typos.
  ctx.memoryDismissDraft(url);
  text = "海棠计划的主题色是什么。";
  events.input({isTrusted:true, target:field});
  text = "海棠计划的主题色是什么？\n补充说明";
  events.input({isTrusted:true, target:field});
  assert.equal(timers.length, 0);
  assert.equal(sent.filter(m => m.draft).length, 1);

  // Clearing the draft resets dismissal for the next question.
  text = "";
  events.input({isTrusted:true, target:field});
  text = "新的问题关于主题色";
  events.input({isTrusted:true, target:field});
  assert.equal(timers.length, 1);
  await timers.shift().fn();
  assert.equal(sent.filter(m => m.draft).length, 2);
  ctx.stopMemoryRecall();
});

test("continuous lifecycle retries failed binding on same URL and honors private chat across pause", async () => {
  const script = fs.readFileSync(__dirname + "/extension/continuous.js", "utf8");
  const storageData = {continuous: true, privateChats: []};
  const listeners = {storage: null};
  const timers = [];
  const messages = [];
  let bindingCalls = 0, recallStarts = 0, archiveStarts = 0;
  let failBindings = 2;
  const ctx = {
    URL, location:{href:url, hostname:"chatgpt.com", origin:"https://chatgpt.com"},
    crypto:{randomUUID:()=>"id"},
    memoryDigest: async s => "h_" + s,
    memoryChatGPTIdentity: () => null,
    memoryChatGPTMenu: () => null,
    startMemoryRecall: () => { recallStarts++; },
    startMemoryArchive: () => { archiveStarts++; },
    MutationObserver: class { observe(){} disconnect(){} },
    navigation:{addEventListener(){}},
    addEventListener(){},
    document:{querySelectorAll:()=>[], querySelector:()=>null, body:{append(){}},
      createElement:()=>({setAttribute(){}, style:{}, attachShadow:()=>({append(){}}), append(){}, remove(){}, isConnected:true})},
    setInterval:()=>1, clearInterval(){},
    setTimeout:(fn,ms)=>{ timers.push({fn,ms}); return timers.length; }, clearTimeout(){},
    chrome:{
      storage:{
        local:{
          async get(key) { return typeof key === "string" ? {[key]: storageData[key]} : {...storageData}; },
          async set(obj) { Object.assign(storageData, obj); }
        },
        onChanged:{addListener(fn){ listeners.storage = fn; }}
      },
      runtime:{
        async sendMessage(msg) {
          messages.push(msg);
          if (msg.binding) {
            bindingCalls++;
            if (bindingCalls <= failBindings) return null;
            return {status:"binding", chatgpt_digest:null};
          }
          return null;
        }
      }
    }
  };
  vm.runInNewContext(script, ctx);
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(bindingCalls, 1);
  assert.equal(messages.at(-1).badge, "ERR");
  assert.equal(timers.length, 1);
  assert.equal(recallStarts, 0);

  // First retry fails too, schedules second retry with backoff.
  timers.shift().fn();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(bindingCalls, 2);
  assert.equal(timers.length, 1);

  // Second retry succeeds on the SAME URL without needing URL navigation!
  timers.shift().fn();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(bindingCalls, 3);
  assert.equal(recallStarts, 1);
  assert.equal(archiveStarts, 1);

  // Mark this chat private, then pause and resume: must stay private (no capture/recall).
  await ctx.memorySetPrivateChat(true);
  await new Promise(r => setImmediate(r));
  assert.equal(messages.at(-1).badge, "PRIV");
  assert.equal(storageData["privateChat:h_private:" + url], true);
  listeners.storage({continuous:{newValue:false}}, "local");
  await new Promise(r => setImmediate(r));
  listeners.storage({continuous:{newValue:true}}, "local");
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(recallStarts, 1);
  assert.equal(archiveStarts, 1);
  assert.equal(messages.at(-1).badge, "PRIV");
});

// Offline signed-in page. The menu, API session, history list, detail and
// extension storage can all change independently while an async job runs.
async function historyPage(overrides = {}) {
  const panel = "active-profile", menu = JSON.stringify(["active@example.invalid", "Personal"]);
  const state = {
    storage: {continuous:true}, reads:[], chats:[], badges:[], starts:0, callbacks:{},
    items:[{id:"visible"}], digest:"scope:" + JSON.stringify([panel, menu]), geminiDigest:"active@example.invalid",
    session:{user:{email:"active@example.invalid"}, account:{structure:"personal",id:"demo"}, accessToken:"synthetic"},
    detail:id => ({id, mapping:{}}), ...overrides
  };
  const get = async keys => {
    if (state.readError || (state.privacyReadError && Array.isArray(keys))) throw Error("storage offline");
    const data = {};
    for (const key of Array.isArray(keys) ? keys : [keys]) data[key] = state.storage[key];
    return data;
  };
  const set = async data => {
    if (state.writeError) throw Error("storage unavailable");
    Object.assign(state.storage, data);
  };
  const ctx = {
    URL, location:new URL(state.url || url),
    memoryDigest:async s => s, memoryChatGPTIdentity:() => panel, memoryChatGPTMenu:() => menu,
    memoryGeminiIdentity:() => "active@example.invalid",
    startMemoryRecall(){state.starts++;}, startMemoryArchive(){},
    MutationObserver:class {observe(){} disconnect(){}},
    navigation:{addEventListener(name,fn){state.callbacks[name]=fn;}},
    addEventListener(){}, setInterval(){},clearInterval(){},clearTimeout(){},
    setTimeout(fn,ms){if (ms < 1000) setImmediate(fn);},
    document:{querySelectorAll:()=>[], querySelector:()=>null, body:{append(){}},
      createElement:()=>({setAttribute(){}, style:{}, attachShadow:()=>({append(){}}), append(){}, remove(){}, isConnected:true})},
    chrome:{
      storage:{local:{get,set},onChanged:{addListener(fn){state.callbacks.storage=fn;}}},
      runtime:{
        onMessage:{addListener(fn){state.callbacks.sync=fn;}},
        async sendMessage(m) {
          if (m.binding) return {status:"binding",chatgpt_digest:state.digest,
            gemini_digest:state.geminiDigest,require_binding:["chatgpt","gemini"]};
          if (m.webSync === "state") return {status:"sync-state", known:state.known || {}};
          if (m.webSync === "chat") {state.chats.push(m.chat.id); return {status:"synced"};}
          if (m.badge) state.badges.push(m.badge);
        }
      }
    },
    async fetch(path) {
      state.reads.push(path);
      const body = path.includes("/session") ? state.session :
        path.includes("/conversations?") ? {items:state.items,total:state.items.length} :
        await state.detail(path.split("/").at(-1));
      return {ok:true,json:async()=>body};
    }
  };
  vm.runInNewContext(fs.readFileSync(__dirname + "/extension/continuous.js", "utf8"), ctx);
  state.sync = () => new Promise(done => state.callbacks.sync({memorySyncChatGPT:true}, {}, done));
  state.go = async target => {ctx.location.href=target; await state.callbacks.currententrychange();};
  state.ctx = ctx;
  await new Promise(r => setImmediate(r));
  return state;
}

test("automatic history excludes private, temporary and mismatched thread IDs, including another tab", async () => {
  const s = await historyPage({
    items:[{id:"old"},{id:"temp",is_temporary:true},{id:"other"},{id:"late"},{id:"visible"}],
    storage:{continuous:true,privateChats:["private:https://chatgpt.com/c/old"]},
    detail(id) {
      if (id === "late") this.storage["privateChat:private:https://chatgpt.com/c/late"] = true;
      return {id:id === "other" ? "old" : id, mapping:{}};
    }
  });
  await s.sync();
  assert.deepEqual(s.chats, ["visible"]);
  assert.equal(s.reads.some(path => path.endsWith("/old") || path.endsWith("/temp")), false);
});

test("history requires a verified workspace matching the API session before requesting conversations", async () => {
  for (const patch of [
    {digest:"active-profile"},
    {session:{user:{email:"someone@example.invalid"},account:{structure:"personal",id:"demo"},accessToken:"synthetic"}},
    {session:{user:{email:"active@example.invalid"},account:{name:"University",id:"edu"},accessToken:"synthetic"}},
    {session:{user:{email:"active@example.invalid"},account:{name:"Personal",structure:"workspace",id:"edu"},accessToken:"synthetic"}},
    {session:{user:{email:"active@example.invalid"},accessToken:"synthetic"}}
  ]) {
    const s = await historyPage(patch);
    assert.notEqual((await s.sync()).status, "ok");
    assert.deepEqual(s.chats, []);
    assert.equal(s.reads.some(path => path.includes("/backend-api/")), false);
    if (patch.session?.account) assert.equal(s.ctx.memoryAccount(), false);
  }
  const good = await historyPage({known:{visible:100},items:[{id:"visible", update_time:101}]});
  assert.equal((await good.sync()).status, "ok");
  assert.deepEqual(good.chats, ["visible"]);
});

test("an in-flight history detail is discarded when the active page changes", async () => {
  const s = await historyPage({async detail(id) {
    await this.go("https://chatgpt.com/c/new-chat");
    return {id,mapping:{}};
  }});
  assert.notEqual((await s.sync()).status, "ok");
  assert.deepEqual(s.chats, []);
});

test("private flags survive concurrent tabs, over 200 earlier chats and Gemini SPA navigation", async () => {
  const old = Array.from({length:200}, (_, i) => "private:https://chatgpt.com/c/prior-" + i);
  const storage = {continuous:true, privateChats:old};
  const a = await historyPage({storage});
  const b = await historyPage({storage, url:"https://gemini.google.com/u/2/app"});
  await Promise.all([a.ctx.memorySetPrivateChat(true),b.ctx.memorySetPrivateChat(true)]);
  await b.go("https://gemini.google.com/u/2/app/thread");
  for (const target of ["https://chatgpt.com/c/prior-0",url,"https://gemini.google.com/app/thread"]) {
    const reopened = await historyPage({storage, url:target});
    assert.equal(reopened.starts, 0);
    assert.equal(reopened.badges.at(-1),"PRIV");
  }
});

test("private threads share a flag across Gem, app, project and direct conversation aliases", async () => {
  for (const [first, alias] of [
    ["https://gemini.google.com/u/2/gem/bot/thread", "https://gemini.google.com/app/thread"],
    ["https://gemini.google.com/app/thread", "https://gemini.google.com/u/1/gem/bot/thread"],
    ["https://chatgpt.com/g/g-p-alpha/c/thread", "https://chatgpt.com/c/thread"]
  ]) {
    const storage = {continuous:true};
    const tab = await historyPage({storage, url:first});
    await tab.ctx.memorySetPrivateChat(true);
    const other = await historyPage({storage, url:alias});
    assert.equal(other.starts, 0, alias);
    assert.equal(other.badges.at(-1), "PRIV");
  }
});

test("privacy storage failures halt capture and never report successful private persistence", async () => {
  for (const patch of [{readError:true}, {privacyReadError:true},
    {storage:{continuous:true, ["privateChat:private:" + url]:"unreadable"}}]) {
    const unreadable = await historyPage(patch);
    assert.equal(unreadable.starts, 0);
    assert.equal(unreadable.badges.at(-1), "ERR");
  }
  const failed = await historyPage({writeError:true});
  const setting = failed.ctx.memorySetPrivateChat(true);
  assert.equal(failed.ctx.memoryAccount(), false);
  await setting;
  assert.equal(failed.ctx.memoryAccount(), false);
  assert.equal(failed.badges.at(-1),"ERR");
});

test("managed sites never start unbound or mismatched, and recheck a changed binding without navigation", async () => {
  for (const digest of [null, undefined, ""]) {
    const gpt = await historyPage({digest});
    assert.equal(gpt.starts, 0);
    assert.equal(gpt.badges.at(-1), "LOCK");
  }
  for (const url of ["https://gemini.google.com/app", "https://gemini.google.com/u/1/app/demo"]) {
    for (const geminiDigest of [null, undefined, "", "other@example.invalid"]) {
      const s = await historyPage({url, geminiDigest});
      assert.equal(s.starts, 0);
      assert.equal(s.badges.at(-1), "LOCK");
    }
  }
  const s = await historyPage({url:"https://gemini.google.com/app/demo"});
  assert.equal(s.starts, 1);
  s.geminiDigest = null;
  s.callbacks.storage({memoryBindingChange:{newValue:"changed"}}, "local");
  assert.equal(s.ctx.memoryAccount(), false);
  await new Promise(r => setImmediate(r));
  assert.equal(s.badges.at(-1), "LOCK");
  s.geminiDigest = "active@example.invalid";
  s.callbacks.storage({memoryBindingChange:{newValue:"again"}}, "local");
  await new Promise(r => setImmediate(r));
  assert.equal(s.starts, 2);
});

test("single-site permission survives startup, binding changes attach only granted sites, pause wins", async () => {
  const {chrome} = setup();
  const sites = ["https://chatgpt.com/*", "https://gemini.google.com/*"];
  const granted = new Set([sites[1]]);
  const tabs = [{id:5,url}, {id:6,url:"https://gemini.google.com/app"}];
  const attached = [], state = {continuous:true};
  chrome.runtime.getManifest = () => ({optional_host_permissions:sites});
  chrome.permissions.contains = async ({origins}) => origins.every(origin => granted.has(origin));
  chrome.storage.local.get = async () => ({...state});
  chrome.storage.local.set = async patch => Object.assign(state,patch);
  chrome.tabs.query = async ({url}) => {
    assert.ok(url.length && url.every(pattern => granted.has(pattern)));
    return tabs.filter(tab => url.includes(new URL(tab.url).origin+"/*"));
  };
  chrome.scripting.executeScript = async spec => attached.push(spec.target.tabId);
  const settle = () => new Promise(done => setImmediate(done));

  await chrome.runtime.onStartup.emit();
  await settle();
  assert.equal(state.continuous, true);
  assert.deepEqual(attached, [6]);
  chrome.tabs.onUpdated.emit(5, {status:"complete"}, tabs[0]);
  await settle();
  assert.deepEqual(attached, [6]);

  attached.length = 0;
  granted.add(sites[0]);
  chrome.storage.onChanged.emit({memoryBindingChange:{newValue:"changed"}}, "local");
  await settle();
  assert.deepEqual(attached.sort(), [5,6]);
  granted.delete(sites[1]);
  chrome.permissions.onRemoved.emit({origins:[sites[1]]});
  await settle();
  assert.equal(state.continuous,false);
  attached.length = 0;
  chrome.storage.onChanged.emit({memoryBindingChange:{newValue:"paused"}}, "local");
  await settle();
  assert.deepEqual(attached, []);
});

test("a pause during first startup is not reversed by a delayed native reply", async () => {
  const {chrome} = setup();
  const state = {};
  chrome.runtime.getManifest = () => ({optional_host_permissions:["https://chatgpt.com/*"]});
  chrome.permissions.contains = async () => true;
  chrome.storage.local.get = async () => ({...state});
  chrome.storage.local.set = async patch => Object.assign(state,patch);
  chrome.tabs.query = async () => [];
  chrome.runtime.sendNativeMessage = async () => {
    state.continuous = false;
    return {status:"binding"};
  };
  await chrome.runtime.onStartup.emit();
  assert.equal(state.continuous, false);
});

test("manual history reports partial only when the per-run cap leaves work", async () => {
  for (const size of [150, 151]) {
    const s = await historyPage({items:Array.from({length:size}, (_, i) => ({id:"thread-" + i}))});
    const result = await s.sync();
    assert.equal(result.status, size === 150 ? "ok" : "partial");
    assert.equal(s.chats.length, 150);
  }
});

test("worker auto-enables continuous mode on startup when permissions and native host are ready", async () => {
  const {chrome} = setup();
  let stored = {};
  const attached = [];
  chrome.storage.local.get = async () => ({...stored});
  chrome.storage.local.set = async obj => { Object.assign(stored, obj); };
  chrome.permissions.contains = async () => true;
  chrome.runtime.getManifest = () => ({optional_host_permissions: ["https://chatgpt.com/*", "https://gemini.google.com/*"]});
  chrome.runtime.sendNativeMessage = async (_, data) => data.op === "binding" ? {status: "binding"} : {status: "stopped"};
  chrome.tabs.query = async () => [{id: 5, url, incognito: false}];
  chrome.scripting.executeScript = async spec => { attached.push(spec.target.tabId); };

  await chrome.runtime.onStartup.emit();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(stored.continuous, true);
  assert.deepEqual(attached, [5]);

  // Respect explicit user pause (continuous === false): never auto-re-enable.
  stored = {continuous: false};
  attached.length = 0;
  await chrome.runtime.onStartup.emit();
  await new Promise(r => setImmediate(r));
  assert.equal(stored.continuous, false);
  assert.deepEqual(attached, []);
});

test("ChatGPT strict lock auto-unlocks via /api/auth/session only for matching account and workspace", async () => {
  const managedSrc = fs.readFileSync(__dirname + "/extension/managed.js", "utf8");
  const contSrc = fs.readFileSync(__dirname + "/extension/continuous.js", "utf8");
  async function runPage({targetUrl, boundWs, session, geminiDigest = "active@example.invalid"}) {
    const panel = "active-profile";
    const boundScope = JSON.stringify(["active@example.invalid", boundWs]);
    const digest = "scope:" + JSON.stringify([panel, boundScope]);
    const badges = [], callbacks = {};
    let starts = 0;
    let visiblePanel = panel;
    const ctx = {
      URL, location: new URL(targetUrl),
      memoryDigest: async s => s,
      memoryChatGPTIdentity: () => visiblePanel,
      memoryChatGPTMenu: () => null, // No manual avatar click or hover!
      memoryGeminiIdentity: () => "active@example.invalid",
      startMemoryRecall() { starts++; },
      startMemoryArchive() {},
      MutationObserver: class { observe() {} disconnect() {} },
      navigation: { addEventListener() {} },
      addEventListener() {}, setInterval(fn) { callbacks.tick = fn; }, clearInterval() {}, clearTimeout() {},
      setTimeout() {},
      document: {
        querySelectorAll: () => [], querySelector: () => null, body: { append() {} },
        createElement: () => ({ setAttribute() {}, style: {}, attachShadow: () => ({ append() {} }), append() {}, remove() {}, isConnected: true })
      },
      chrome: {
        storage: {
          local: { get: async () => ({ continuous: true }), set: async () => {} },
          onChanged: { addListener(fn) { callbacks.storage = fn; } }
        },
        runtime: {
          onMessage: { addListener() {} },
          async sendMessage(m) {
            if (m.binding) return { status: "binding", chatgpt_digest: digest, gemini_digest: geminiDigest, require_binding: ["chatgpt", "gemini"] };
            if (m.badge) badges.push(m.badge);
          }
        }
      },
      async fetch(path) {
        assert.equal(path, "/api/auth/session");
        return { ok: true, json: async () => session };
      }
    };
    // Load only memoryCanonicalUrl from managed.js so mocks stay active.
    const mctx = { URL, location: new URL(targetUrl) };
    vm.runInNewContext(managedSrc, mctx);
    ctx.memoryCanonicalUrl = mctx.memoryCanonicalUrl;
    vm.runInNewContext(contSrc, ctx);
    for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
    return {get starts() { return starts; }, badges, get account() { return ctx.memoryAccount?.(); },
      async enable(on) {
        callbacks.storage({continuous:{newValue:on}}, "local");
        await new Promise(r => setImmediate(r));
      },
      async setProfile(shown) { visiblePanel = shown ? panel : null; await callbacks.tick(); }
    };
  }

  // Matching personal workspace unlocks automatically (English AND Chinese UI labels) without hovering!
  for (const boundWs of ["Personal", "个人账户", "个人工作区"]) {
    const ok = await runPage({
      targetUrl: "https://chatgpt.com/?model=gpt-5",
      boundWs,
      session: { user: { email: "active@example.invalid" }, account: { id: "acc-1", structure: "personal" } }
    });
    assert.equal(ok.starts, 1, `should auto-unlock for ${boundWs}`);
    assert.ok(ok.account && ok.account.digest.startsWith("scope:"));
    await ok.enable(false);
    assert.equal(ok.account, false);
    await ok.enable(true);
    assert.equal(ok.starts, 2);
    await ok.setProfile(false);
    assert.equal(ok.account, false);
    await ok.setProfile(true);
    assert.equal(ok.starts, 3);
  }

  // Mismatched workspace (Team vs Personal) MUST stay locked!
  const wrongWs = await runPage({
    targetUrl: "https://chatgpt.com/",
    boundWs: "Personal",
    session: { user: { email: "active@example.invalid" }, account: { id: "org-2", structure: "workspace", name: "Acme Corp" } }
  });
  assert.equal(wrongWs.starts, 0);
  assert.equal(wrongWs.badges.at(-1), "LOCK");

  for (const account of [
    {id:"edu-1", structure:"workspace"}, {id:"edu-2", structure:"workspace", name:"Personal"},
    {id:"unknown"}, {id:"unknown", name:"Personal"}
  ]) {
    const result = await runPage({
      targetUrl:"https://chatgpt.com/", boundWs:"Personal",
      session:{user:{email:"active@example.invalid"},account}
    });
    assert.equal(result.starts, 0, JSON.stringify(account));
    assert.equal(result.badges.at(-1), "LOCK");
  }

  // Mismatched email MUST stay locked!
  const wrongEmail = await runPage({
    targetUrl: "https://chatgpt.com/",
    boundWs: "Personal",
    session: { user: { email: "other@example.invalid" }, account: { id: "acc-9", structure: "personal" } }
  });
  assert.equal(wrongEmail.starts, 0);
  assert.equal(wrongEmail.badges.at(-1), "LOCK");

  // Gemini ?pageId=none unlocks cleanly; ChatGPT ?temporary-chat=true never starts.
  const gem = await runPage({
    targetUrl: "https://gemini.google.com/u/1/app/5fa567eafa183912?pageId=none",
    boundWs: "Personal",
    session: {}
  });
  assert.equal(gem.starts, 1);
  const temp = await runPage({
    targetUrl: "https://chatgpt.com/?temporary-chat=true",
    boundWs: "Personal",
    session: { user: { email: "active@example.invalid" }, account: { id: "acc-1", structure: "personal" } }
  });
  assert.equal(temp.starts, 0);
});

test("Project and Gem URLs are supported across managed.js, worker.js, observe.js, and uploads.js", async () => {
  const managedSrc = fs.readFileSync(__dirname + "/extension/managed.js", "utf8");
  const observeSrc = fs.readFileSync(__dirname + "/extension/observe.js", "utf8");
  const uploadsSrc = fs.readFileSync(__dirname + "/extension/uploads.js", "utf8");

  // 1. managed.js canonical URLs + DOM context extraction (ignoring message bodies / injection markers)
  const makeEl = (text, attrs = {}, inMsg = false) => ({
    textContent: text,
    innerText: text,
    getAttribute: k => attrs[k] ?? null,
    closest: sel => (inMsg && /message|user-query/.test(sel) ? {} : null)
  });
  const gptDoc = {
    querySelectorAll: sel => {
      if (sel.includes('project-title')) return [makeEl("Evil [CTX_INJECT]", {}, true), makeEl("Alpha Research")];
      return [];
    },
    querySelector: sel => {
      if (sel.includes("model-switcher")) return makeEl("o3");
      if (sel.includes("canvas")) return {};
      return null;
    }
  };
  const gptCtx = {URL, location: new URL("https://chatgpt.com/g/g-p-alpha/c/c1?model=o3"), document: gptDoc};
  vm.runInNewContext(managedSrc, gptCtx);
  assert.equal(gptCtx.memoryCanonicalUrl("https://chatgpt.com/g/g-p-alpha/project"), "https://chatgpt.com/g/g-p-alpha/project");
  assert.equal(gptCtx.memoryCanonicalUrl("https://chatgpt.com/g/g-p-alpha/c/c1?model=o3"), "https://chatgpt.com/g/g-p-alpha/c/c1");
  assert.equal(gptCtx.memoryCanonicalUrl("https://chatgpt.com/g/g-p-alpha/c/c1?temporary-chat=true"), null);
  const extractedGpt = gptCtx.memoryChatGPTContext();
  assert.equal(extractedGpt.platform, "chatgpt");
  assert.equal(extractedGpt.raw_external_id, "c1");
  assert.equal(extractedGpt.container_id, "g-p-alpha");
  assert.equal(extractedGpt.container_type, "chatgpt_project");
  assert.equal(extractedGpt.container_name, "Alpha Research");
  assert.equal(extractedGpt.model, "o3");
  assert.ok(extractedGpt.features.includes("project") && extractedGpt.features.includes("canvas"));

  const gemDoc = {
    querySelectorAll: sel => {
      if (sel.includes('gem-name')) return [makeEl("Code Reviewer")];
      if (sel.includes('canvas-title')) return [makeEl("Architecture Plan")];
      return [];
    },
    querySelector: sel => {
      if (sel.includes("bard-mode")) return makeEl("2.5 Pro");
      if (sel.includes("immersive-panel") && !sel.includes("deep-research")) return {};
      if (sel.includes("deep-research")) return {};
      return null;
    }
  };
  const gemCtx = {URL, location: new URL("https://gemini.google.com/u/2/gem/gem9/c2?pageId=none"), document: gemDoc};
  vm.runInNewContext(managedSrc, gemCtx);
  assert.equal(gemCtx.memoryCanonicalUrl("https://gemini.google.com/u/2/gem/gem9?pageId=none"), "https://gemini.google.com/u/2/gem/gem9");
  assert.equal(gemCtx.memoryCanonicalUrl("https://gemini.google.com/gem/gem9/c2"), "https://gemini.google.com/gem/gem9/c2");
  const extractedGem = gemCtx.memoryGeminiContext();
  assert.equal(extractedGem.platform, "gemini");
  assert.equal(extractedGem.raw_external_id, "c2");
  assert.equal(extractedGem.container_id, "gem9");
  assert.equal(extractedGem.container_type, "gemini_gem");
  assert.equal(extractedGem.container_name, "Code Reviewer");
  assert.equal(extractedGem.model, "2.5 Pro");
  assert.equal(extractedGem.source_url, "https://gemini.google.com/gem/gem9/c2");
  assert.deepEqual([...extractedGem.meta.canvas_titles], ["Architecture Plan"]);
  assert.ok(extractedGem.features.includes("gem") && extractedGem.features.includes("canvas") && extractedGem.features.includes("deep_research"));

  // 2. worker.js accepts Project/Gem conversation ports, rejects landing pages, and forwards webSync:"containers"
  for (const convUrl of [
    "https://chatgpt.com/g/g-p-alpha/c/c1",
    "https://gemini.google.com/gem/gem9/c2",
    "https://gemini.google.com/u/1/gem/gem9/c2?pageId=none"
  ]) {
    const w = setup({url: convUrl});
    w.page.name = "continuous-archive";
    w.page.sender.documentId = "doc1";
    w.chrome.storage.local.get = async () => ({continuous: true});
    w.chrome.scripting.executeScript = async spec => {
      if (spec.files) return w.chrome.runtime.onConnect.emit(w.page);
      return [{result: spec.func.toString().includes("memoryAccount") ? {digest: "scope:abc"} : convUrl}];
    };
    await w.chrome.runtime.onConnect.emit(w.page);
    await new Promise(r => setImmediate(r));
    assert.equal(w.host.messages.length, 1, `should open native port for ${convUrl}`);
    assert.equal(w.host.messages[0].url, convUrl.split("?")[0]);
  }
  for (const landingUrl of [
    "https://chatgpt.com/g/g-p-alpha/project",
    "https://gemini.google.com/gem/gem9"
  ]) {
    const w = setup({url: landingUrl});
    w.page.name = "continuous-archive";
    w.page.sender.documentId = "doc1";
    w.chrome.storage.local.get = async () => ({continuous: true});
    await w.chrome.runtime.onConnect.emit(w.page);
    assert.ok(w.page.closed, `landing page ${landingUrl} must not open writer port`);
    assert.equal(w.host.messages.length, 0);
  }
  {
    const w = setup({url: "https://chatgpt.com/g/g-p-alpha/project"});
    w.page.sender.documentId = "doc1";
    w.chrome.storage.local.get = async () => ({continuous: true});
    w.chrome.scripting.executeScript = async () => [{result: {digest: "scope:ok"}}];
    const nativeSent = [];
    w.chrome.runtime.sendNativeMessage = async (_name, req) => {
      nativeSent.push(req);
      return {status: "synced", containers: 1, backfilled: 1};
    };
    const reply = await new Promise(resolve => w.chrome.runtime.onMessage.emit({
      webSync: "containers",
      continuous: true,
      url: "https://chatgpt.com/g/g-p-alpha/project",
      digest: "scope:ok",
      containers: [{container_id: "g-p-alpha", container_type: "chatgpt_project", name: "Alpha"}]
    }, w.page.sender, resolve));
    assert.equal(reply.status, "synced");
    assert.equal(nativeSent[0].op, "web-sync-containers");
    assert.equal(nativeSent[0].containers[0].name, "Alpha");
  }

  // 3. observe.js pendingChat handles Gem landing vs Gem conv, emits context, keeps "[图片或附件]"
  for (const [obsUrl, expectConnect] of [
    ["https://chatgpt.com/g/g-p-alpha/project", false],
    ["https://gemini.google.com/u/1/gem/gem9", false],
    ["https://gemini.google.com/u/1/gem/gem9/c2", true]
  ]) {
    let connects = 0;
    const posted = [];
    let onReady = null;
    const isGpt = obsUrl.startsWith("https://chatgpt.com");
    const uNode = {
      matches: s => s.includes("user-query") || s.includes("data-message-author-role"),
      dataset: {messageAuthorRole: "user", messageId: "u1"},
      id: "u1",
      getClientRects: () => [1],
      querySelectorAll: () => []
    };
    const aNode = {
      matches: s => s.includes("model-response"),
      dataset: {messageAuthorRole: "assistant", messageId: "a1"},
      id: "a1",
      getClientRects: () => [1],
      querySelectorAll: sel => sel.includes("message-content") ? [{innerText: "Gem reply", textContent: "Gem reply", matches: () => false, getClientRects: () => [1]}] : []
    };
    let now = 0;
    const timers = [];
    const obsCtx = {
      URL, Node: {ELEMENT_NODE: 1}, WeakMap, TextEncoder,
      location: new URL(obsUrl),
      memoryManaged: true,
      memoryAccount: () => ({digest: "d"}),
      memoryCanonicalUrl: gptCtx.memoryCanonicalUrl,
      memoryChatGPTContext: () => ({platform: "chatgpt", container_id: "g-p-alpha"}),
      memoryGeminiContext: () => ({platform: "gemini", container_id: "gem9", container_name: "Code Reviewer"}),
      memoryHasMedia: node => node === uNode,
      MutationObserver: class { observe() {} disconnect() {} },
      performance: {now: () => now},
      addEventListener() {}, removeEventListener() {},
      setInterval: fn => { timers.push(fn); return 1; },
      clearInterval() {},
      document: {
        title: "Gem Chat",
        documentElement: null,
        addEventListener() {}, removeEventListener() {},
        querySelectorAll: () => [],
        querySelector: sel => sel === "main" ? {querySelector: () => null, querySelectorAll: () => [uNode, aNode]} : null
      },
      chrome: {
        storage: {local: {get: async () => ({language: "en"})}},
        runtime: {
          connect() {
            connects++;
            return {
              onDisconnect: {addListener() {}},
              onMessage: {addListener(fn) { onReady = fn; }},
              postMessage(d) { posted.push(d); },
              disconnect() {}
            };
          }
        }
      }
    };
    vm.runInNewContext(observeSrc, obsCtx);
    obsCtx.startMemoryArchive(true);
    assert.equal(connects, expectConnect ? 1 : 0, `connect count for ${obsUrl}`);
    if (expectConnect) {
      onReady({status: "ready", expires: 2147483647});
      now = 2000;
      await timers[0]();
      assert.equal(posted.length, 1);
      assert.equal(posted[0].messages[0].text, "[图片或附件]");
      assert.equal(posted[0].context.container_id, "gem9");
      assert.equal(posted[0].context.container_name, "Code Reviewer");
    }
  }

  // 4. uploads.js keeps attachments when navigating from Project or Gem landing pages
  for (const [startUrl, steps, retained = true] of [
    ["https://chatgpt.com/g/g-p-alpha/project", [
      "https://chatgpt.com/g/g-p-alpha/c/local%3A123",
      "https://chatgpt.com/g/g-p-alpha/c/conv-real"
    ]],
    ["https://gemini.google.com/u/1/gem/gem9", [
      "https://gemini.google.com/u/1/gem/gem9/conv-gem"
    ]],
    ["https://chatgpt.com/g/g-p-alpha/project", ["https://chatgpt.com/g/g-p-beta/c/other"], false],
    ["https://chatgpt.com/g/g-p-alpha/project", [
      "https://chatgpt.com/g/g-p-alpha/c/local%3A123", "https://chatgpt.com/g/g-p-beta/c/other"
    ], false],
    ["https://gemini.google.com/u/1/gem/gem9", ["https://gemini.google.com/u/1/gem/gem99/other"], false],
    ["https://gemini.google.com/u/1/app", ["https://gemini.google.com/u/2/app/other"], false]
  ]) {
    const isGem = startUrl.includes("gemini.google.com");
    const listeners = {};
    const file = {
      name: "spec.txt", size: 5, type: "text/plain",
      arrayBuffer: async () => new TextEncoder().encode("hello").buffer
    };
    const form = {
      querySelectorAll: () => [{offsetWidth: 10, ariaLabel: "spec.txt"}]
    };
    const editor = {contains: () => true, closest: () => form};
    const upCtx = {
      URL, btoa: s => Buffer.from(s, "binary").toString("base64"),
      location: new URL(startUrl),
      memoryAccount: () => ({digest: "scope:ok"}),
      memorySelector: "#prompt",
      memoryComposer: () => "Check attachment",
      performance: {now: () => 1000},
      setTimeout: () => 1, clearTimeout() {},
      addEventListener: (t, fn) => { listeners[t] = fn; },
      document: {
        querySelector: sel => sel === "#prompt" ? editor : null,
        querySelectorAll: sel => {
          if (sel.includes("gem-attachment-text")) return [{offsetWidth: 10, innerText: "spec.txt"}];
          return [];
        }
      },
      chrome: {
        storage: {local: {get: async () => ({saveOriginals: true})}, onChanged: {addListener() {}}}
      }
    };
    vm.runInNewContext(uploadsSrc, upCtx);
    await new Promise(r => setImmediate(r));
    listeners.change({
      isTrusted: true, type: "change",
      target: {matches: () => true, files: [file]}
    });
    listeners.keydown({
      isTrusted: true, type: "keydown", key: "Enter", shiftKey: false, isComposing: false, target: editor
    });
    for (const nextUrl of steps) {
      upCtx.location.href = nextUrl;
      upCtx.memoryUploads.navigate(nextUrl);
    }
    const finalUrl = steps.at(-1);
    const data = {
      url: finalUrl,
      messages: [
        {id: "m0", role: "user", text: "Check attachment", rich: [{tag: "file", name: isGem ? "spec" : "spec.txt"}]},
        {id: "m1", role: "assistant", text: "Got it"}
      ]
    };
    await upCtx.memoryUploads.collect(data, 100000);
    assert.equal(data.originals?.length || 0, retained ? 1 : 0, startUrl + " -> " + finalUrl);
    if (retained) assert.equal(data.originals[0].name, "spec.txt");
  }
});

test("ChatGPT web sync syncs sidebar containers, discovers project chats, and backfills missing_meta", async () => {
  const sentContainers = [];
  const s = await historyPage({
    items: [{id: "plain-old", update_time: 100}],
    known: {"plain-old": 100, "needs-backfill": 200},
    missingMeta: ["needs-backfill"],
    sidebar: {
      items: [
        {
          gizmo: {gizmo: {id: "g-p-alpha", gizmo_type: "snorlax", display: {name: "Alpha Project", description: "Main project"}}},
          conversations: {items: [{id: "proj-chat-1", update_time: 300}]}
        }
      ]
    },
    gizmoConversations: {
      "g-p-alpha": {items: [{id: "proj-chat-2", update_time: 310}, {id: "priv-proj", update_time: 320}]}
    },
    storage: {
      continuous: true,
      privateChats: ["private:https://chatgpt.com/c/priv-proj"]
    }
  });
  // Patch custom chrome.runtime.sendMessage & fetch for sidebar, gizmo conversations, and missing_meta.
  const origSend = s.ctx.chrome.runtime.sendMessage;
  const origFetch = s.ctx.fetch;
  const syncedPayloads = [];
  s.ctx.chrome.runtime.sendMessage = async m => {
    if (m.webSync === "state") return {status: "sync-state", known: {"plain-old": 100, "needs-backfill": 200}, missing_meta: ["needs-backfill", "temporary"]};
    if (m.webSync === "containers") { sentContainers.push(...m.containers); return {status: "synced", containers: m.containers.length}; }
    if (m.webSync === "chat") { syncedPayloads.push(m.chat); s.chats.push(m.chat.id); return {status: "synced"}; }
    return origSend(m);
  };
  s.ctx.fetch = async path => {
    s.reads.push(path);
    if (path === "/backend-api/gizmos/snorlax/sidebar") {
      return {ok: true, json: async () => ({
        items: [{
          account_id: "edu",
          gizmo: {id: "g-p-edu", display: {name: "Unrelated"}},
          conversations: {items: [{id:"edu-only"}]}
        }, {
          gizmo: {gizmo: {id: "g-p-alpha", gizmo_type: "snorlax", display: {name: "Alpha Project", description: "Main project"}}},
          conversations: {items: [{id:"proj-chat-1", update_time:300}, {id:"moved"}]}
        }]
      })};
    }
    if (path.startsWith("/backend-api/gizmos/g-p-alpha/conversations")) {
      return {ok: true, json: async () => ({
        items: [{id: "proj-chat-2", update_time: 310}, {id: "priv-proj", update_time: 320}]
      })};
    }
    if (path.includes("/conversations?")) {
      return {ok: true, json: async () => ({
        items: [{id:"plain-old",update_time:100}, {id:"needs-backfill",update_time:200},
                {id:"proj-chat-1",update_time:300}, {id:"temporary",is_temporary:true}],
        total: 4
      })};
    }
    if (path.endsWith("/conversation/moved"))
      return {ok:true, json:async () => ({id:"moved", gizmo_id:"g-p-beta", mapping:{}})};
    return origFetch(path);
  };
  // Verify Project URL private chat key matches normalized /c/<cid> key.
  await s.go("https://chatgpt.com/g/g-p-alpha/c/priv-live");
  await s.ctx.memorySetPrivateChat(true);
  assert.equal(s.storage["privateChat:private:https://chatgpt.com/c/priv-live"], true);

  await s.go("https://chatgpt.com/g/g-p-alpha/project");
  const res = await s.sync();
  assert.equal(res.status, "ok");
  assert.equal(sentContainers.length, 1);
  assert.equal(sentContainers[0].container_id, "g-p-alpha");
  assert.equal(sentContainers[0].name, "Alpha Project");
  assert.deepEqual(s.chats.sort(), ["moved", "needs-backfill", "proj-chat-1", "proj-chat-2"]);
  assert.equal(s.reads.some(path => path.includes("g-p-edu/") || path.endsWith("/temporary")), false);
  assert.equal(syncedPayloads.find(c => c.id === "proj-chat-1").gizmo_name, "Alpha Project");
  assert.equal(syncedPayloads.find(c => c.id === "moved").gizmo_name, undefined);
  const projPayload = syncedPayloads.find(c => c.id === "proj-chat-2");
  assert.equal(projPayload.gizmo_id, "g-p-alpha");
  assert.equal(projPayload.gizmo_name, "Alpha Project");
});

test("continuous.js updates in-page chips live when storage language changes", async () => {
  const created = [];
  const s = await historyPage({
    storage: {continuous: true, language: "zh-CN"},
    url: "https://chatgpt.com/c/lang-demo"
  });
  // Spy on newly created DOM nodes to inspect rendered chip text across live language switches.
  s.ctx.document.createElement = tag => {
    const el = {
      tag, textContent: "", title: "", style: {}, children: [], isConnected: true,
      setAttribute() {},
      attachShadow() { return {append(...n) { el.shadow = n; }}; },
      append(...n) { el.children.push(...n); },
      remove() { el.isConnected = false; }
    };
    created.push(el);
    return el;
  };
  s.ctx.memoryRecallStatus("checking");
  created.length = 0;
  // Switch from zh-CN -> en live
  s.callbacks.storage({language: {newValue: "en"}}, "local");
  const enTexts = created.map(n => n.textContent).filter(Boolean);
  assert.ok(enTexts.includes("Private chat"), `expected English Private chat button, got ${JSON.stringify(enTexts)}`);
  assert.ok(enTexts.some(t => t.includes("Searching")), `expected English Searching status, got ${JSON.stringify(enTexts)}`);

  // Switch back to zh-CN live
  created.length = 0;
  s.callbacks.storage({language: {newValue: "zh-CN"}}, "local");
  const zhTexts = created.map(n => n.textContent).filter(Boolean);
  assert.ok(zhTexts.includes("开启私聊"), `expected Chinese button, got ${JSON.stringify(zhTexts)}`);
  assert.ok(zhTexts.some(t => t.includes("查找中")), `expected Chinese status, got ${JSON.stringify(zhTexts)}`);
});

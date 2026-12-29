// Hold only references to explicitly selected files in this document. Never
// persist a draft or query an upload URL. The host only receives confirmed turns.
(() => {
  if (globalThis.memoryUploads) return;
  const gemini = location.hostname === "gemini.google.com";
  const users = gemini ? "main user-query" :
    'main [data-accepted-prompt-id],main [data-message-author-role="user"]';
  const allowed = new Map(Object.entries({
    png:"image/png", jpg:"image/jpeg", jpeg:"image/jpeg", gif:"image/gif", webp:"image/webp",
    pdf:"application/pdf", txt:"text/plain", csv:"text/csv"
  }));
  const enabled = () => {
    const account = globalThis.memoryAccount?.();
    return optIn && account && (!gemini || account.digest);
  };
  let optIn = false, draft, timer;
  function clear() {
    clearTimeout(timer);
    draft = undefined;
  }
  chrome.storage.local.get("saveOriginals").then(s => { optIn = s.saveOriginals === true; });
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (changes.saveOriginals) optIn = changes.saveOriginals.newValue === true;
    if (!optIn || changes.continuous) clear();
  });
  addEventListener("pagehide", clear);
  const stem = name => name.replace(/\.[^.]+$/, "");
  function choose(e) {
    if (!e.isTrusted || !enabled()) return;
    if (e.type === "change") {
      if (!e.target.matches?.(gemini ? "uploader input[type=file],images-files-uploader input[type=file]" :
        "form input[type=file]")) return;
    } else if (!e.target.closest?.(gemini ? "rich-textarea" : "form")) return;
    const files = e.dataTransfer?.files || e.target.files;
    if (!files?.length) return;
    const previous = draft && !draft.sent ? draft.items : [];
    clear();
    const items = previous.slice();
    for (const file of files) {
      const type = allowed.get(file.name.split(".").pop().toLowerCase());
      if (!type || (file.type && file.type !== type &&
          !(type === "text/csv" && file.type === "application/vnd.ms-excel")) ||
          !file.size || file.size > 1048576 || file.name.length > 150 ||
          !file.name.includes(".") || file.name.trim() !== file.name ||
          /[<>:"/\\|?*\p{C}\p{Zl}\p{Zp}]/u.test(file.name)) return;
      if (items.some(i => i.file.name === file.name)) return;
      items.push({file,type});
    }
    if (!items.length || items.length > 8 || items.reduce((n,i) => n+i.file.size,0) > 1048576) return;
    draft = {items,url:location.href};
    timer = setTimeout(clear, 10 * 60 * 1000);
  }
  addEventListener("change", choose, true);
  addEventListener("drop", choose, true);

  // Gemini uses a generic image alt. Compare its local preview with the selected
  // image before accepting it. Never infer an image match from position alone.
  async function matchImages(items, previews) {
    if (previews.length > items.length || previews.some(img =>
      !img.complete || !img.naturalWidth || !img.src.startsWith("blob:"))) return new Set();
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 32;
    const ctx = canvas.getContext("2d", {willReadFrequently:true});
    function pixels(source) {
      ctx.clearRect(0,0,32,32);
      ctx.drawImage(source,0,0,32,32);
      return ctx.getImageData(0,0,32,32).data;
    }
    // Read the preview pixels synchronously before the site clears the editor.
    const samples = previews.map(pixels);
    const matches = [];
    for (const {file} of items) {
      const bitmap = await createImageBitmap(file, {resizeWidth:32, resizeHeight:32});
      try {
        const a = pixels(bitmap);
        matches.push(samples.filter(b => a.every((x,i) => Math.abs(x-b[i]) <= 2)));
      } finally { bitmap.close(); }
    }
    // A removed file can still be in the selection. Neither duplicate files
    // nor duplicate previews may decide the match by their array position.
    return new Set(items.filter((_,i) => matches[i].length === 1 &&
      matches.filter(list => list.includes(matches[i][0])).length === 1));
  }
  function send(e) {
    if (!e.isTrusted || !globalThis.memoryAccount?.()) return;
    const editor = document.querySelector(globalThis.memorySelector);
    if (!editor || (draft && draft.url !== location.href)) return;
    if (e.type === "keydown") {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing || !editor.contains(e.target)) return;
    } else {
      const button = e.target.closest?.("button");
      if (!button || button.disabled || !(button.matches('[data-testid="send-button"],.send-button,[data-test-id="send-button"]') ||
        /^(发送|发送提示|发送消息|Send|Send prompt|Send message|Submit)$/i.test(button.ariaLabel))) return;
    }
    const text = globalThis.memoryComposer(location.href,null)?.trim();
    if (!text) return clear();
    // Reuse the send/echo check even when saving files is disabled. A page
    // opened from history must not promote an old correction to a live one.
    const correction = /^(?:(?:更正|纠正|修正|勘误)(?:一下)?[：:，,\s]+|correction\s*[:,-])/i.test(text);
    if (draft?.sent) clear();
    if (correction) {
      draft ??= {items:[],url:location.href};
      Object.assign(draft,{correction:true,sent:true,at:performance.now(),text,
        count:document.querySelectorAll(users).length});
      clearTimeout(timer);
      timer = setTimeout(clear, 120000);
    }
    if (!draft?.items.length || !enabled()) return;
    const previews = [...document.querySelectorAll("gem-media-attachment img")].filter(img => img.offsetWidth);
    const chips = [...document.querySelectorAll("gem-attachment .gem-attachment-text")]
      .filter(el => el.offsetWidth).map(el => el.innerText.trim());
    const form = editor.closest("form");
    const items = draft.items.filter(({file,type}) => {
      if (!gemini) return [...(form?.querySelectorAll("button[aria-label],img[alt]") || [])]
        .some(el => el.offsetWidth && (el.ariaLabel || el.alt) === file.name);
      if (type.startsWith("image/")) return previews.length > 0;
      if (draft.items.filter(i => !i.type.startsWith("image/") && stem(i.file.name) === stem(file.name)).length !== 1) return false;
      return chips.includes(stem(file.name)) || chips.includes(file.name);
    });
    if (!items.length) {
      draft.items = [];
      if (!correction) clear();
      return;
    }
    if (gemini && previews.length) {
      const images = items.filter(i => i.type.startsWith("image/"));
      draft.matches = matchImages(images,previews).catch(() => new Set());
      draft.previewCount = previews.length;
    }
    Object.assign(draft,{sent:true,at:performance.now(),items,text,count:document.querySelectorAll(users).length});
  }
  addEventListener("click",send,true);
  addEventListener("keydown",send,true);
  globalThis.memoryUploads = {
    clear,
    navigate(url) {
      if (!draft || draft.url === url) return;
      if (!url) return clear();
      const oldUrl = new URL(draft.url), nextUrl = new URL(url);
      const from = oldUrl.pathname, to = nextUrl.pathname;
      // A matching filename and prompt are not proof of ownership in another
      // project, Gem, or account slot. Check both hops of a provisional URL.
      const scope = path => gemini
        ? /^\/(?:u\/\d+\/)?(?:app|gem\/[\w-]+)(?=\/|$)/.exec(path)?.[0]
        : /^\/g\/[\w-]+(?=\/|$)/.exec(path)?.[0] || "/";
      if (oldUrl.origin !== nextUrl.origin || scope(from) !== scope(to) ||
          oldUrl.searchParams.get("authuser") !== nextUrl.searchParams.get("authuser")) return clear();
      if (from === to && globalThis.memoryCanonicalUrl?.(url, true)) {
        draft.url = url;
        return;
      }
      if (!draft.sent || performance.now()-draft.at >= 20000) return clear();
      const fromLanding = !gemini
        ? (from === "/" || /^\/g\/[\w-]+\/project$/.test(from) || /^\/g\/g-[\w-]+$/.test(from))
        : /^\/(?:u\/\d+\/)?(?:app|gem\/[\w-]+)$/.test(from);
      // ChatGPT assigns a provisional /c/ route before the server returns
      // the conversation ID. Never read or send a file on that route.
      if (!gemini && fromLanding && !draft.provisional &&
          /^(?:\/g\/[\w-]+)?\/c\/local[\w-]*%[0-9a-f]{2}[\w-]+$/i.test(to)) {
        draft.provisional = true;
        draft.url = url;
        return;
      }
      if (draft.provisional && /^(?:\/g\/[\w-]+)?\/c\/[\w-]+$/.test(to)) {
        draft.provisional = false;
        draft.url = url;
        return;
      }
      const toChat = !gemini
        ? /^(?:\/g\/[\w-]+)?\/c\/[\w-]+$/.test(to)
        : /^\/(?:u\/\d+\/)?(?:app\/[\w-]+|gem\/[\w-]+\/[\w-]+)$/.test(to);
      if (draft.provisional || !fromLanding || !toChat) return clear();
      draft.url = url;
    },
    async collect(data, room) {
      const ticket = draft;
      if (!ticket?.sent || data.url !== ticket.url || !globalThis.memoryAccount?.()) return;
      const index = ticket.count * 2;
      const row = data.messages[index];
      if (!row || row.role !== "user" || row.text !== ticket.text) return clear();
      if (ticket.correction && index === data.messages.length - 2) data.correction = row.id;
      if (!row.rich || !enabled() || !ticket.items.length) return clear();
      const media = [];
      function visit(tree) {
        for (const el of tree) {
          if (el.tag === "img" || el.tag === "file") media.push(el);
          if (el.children) visit(el.children);
        }
      }
      visit(row.rich);
      const originals = [];
      const matched = ticket.matches && media.filter(m => m.tag === "img").length === ticket.previewCount
        ? await ticket.matches : null;
      for (const item of ticket.items) {
        const {file,type} = item;
        const image = type.startsWith("image/");
        if (gemini && image) {
          if (!matched?.has(item)) continue;
        } else if (!media.some(m => m.tag === (image ? "img" : "file") &&
          (m.name === file.name || (gemini && m.name === stem(file.name))))) continue;
        if (4 * Math.ceil(file.size / 3) + 1024 > room || draft !== ticket || !enabled()) continue;
        try {
          const bytes = new Uint8Array(await file.arrayBuffer());
          let binary = "";
          for (let i=0;i<bytes.length;i+=8192) binary += String.fromCharCode(...bytes.subarray(i,i+8192));
          const content = "data:" + type + ";base64," + btoa(binary);
          originals.push({id:row.id,name:file.name,data:content});
          room -= content.length + 1024;
        } catch { /* the local file was removed or changed */ }
      }
      if (ticket !== draft || !enabled() || location.href !== data.url) return;
      clear();
      if (originals.length) data.originals = originals;
    }
  };
})();

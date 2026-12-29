// Plain JSON, never page HTML. The archive reader repeats the allowlist checks
// because stored records may have been produced by an older or untrusted client.
(() => {
  const html = new Set(("p br strong b em i u s del mark sub sup h1 h2 h3 h4 h5 h6 hr " +
    "ol ul li blockquote pre code kbd table caption thead tbody tfoot tr th td").split(" "));
  const math = new Set(("math mrow mi mn mo mtext mspace ms mfrac msqrt mroot mstyle " +
    "mover munder munderover msub msup msubsup mtable mtr mtd mpadded mphantom").split(" "));
  const mathNS = "http://www.w3.org/1998/Math/MathML";
  const files = 'a[download],a[href^="data:" i],[data-file-name],.file-name,.attachment-name,user-query .filename-label,' +
    '[data-accepted-prompt-id] span.truncate[data-state]:not([data-user-message-bubble] *)';
  const media = "img," + files;
  const skip = 'script,style,svg,noscript,iframe,object,embed,template,form,textarea,input,select,' +
    '[hidden],[inert],.sr-only,.cdk-visually-hidden,.screen-reader-user-query-label';
  const raster = /^data:image\/(png|jpeg|gif|webp);base64,[a-z0-9+/]+=*$/i;
  const documentTypes = /^data:(application\/pdf|text\/plain|text\/csv);base64,[a-z0-9+/]+=*$/i;
  function usable(data, image) {
    return typeof data === "string" && data.length <= 300000 &&
      (image ? raster : documentTypes).test(data);
  }
  function label(text, fallback) {
    return (text || "").trim().replace(/[\x00-\x1f/\\\u202a-\u202e\u2066-\u2069]/g, "_")
      .replace(/(?:https?|blob|data):.*/i,"").slice(0,150) || fallback;
  }
  // Normalize only inline text files. Never resolve a blob or a signed URL.
  function inlineFile(href) {
    if (usable(href,false)) return href;
    if (!href || href.length > 300000) return;
    const match = href.match(/^data:(text\/(?:plain|csv))(?:;charset=utf-8)?(;base64)?,(.*)$/i);
    if (!match) return;
    const prefix = "data:" + match[1].toLowerCase() + ";base64,";
    if (match[2]) return prefix + match[3];
    try {
      const bytes = new TextEncoder().encode(decodeURIComponent(match[3]));
      if (bytes.length > 224960) return;
      let binary = "";
      for (let i=0; i<bytes.length; i+=8192)
        binary += String.fromCharCode(...bytes.subarray(i,i+8192));
      return prefix + btoa(binary);
    } catch { /* malformed escapes: keep the label */ }
  }
  function picture(img, budget) {
    const src = img.currentSrc || img.src;
    if (usable(src, true) && src.length <= budget) return src;
    if (budget < 4096) return;
    if (!img.complete || !img.naturalWidth || !img.naturalHeight) return;
    // Draw only pixels already available to this origin. Tainted canvases
    // throw on export; never fetch a second copy or record a signed URL.
    try {
      const canvas = document.createElement("canvas");
      let ratio = Math.min(1, 1024 / Math.max(img.naturalWidth,img.naturalHeight));
      for (let attempt = 0; attempt < 3; attempt++) {
        canvas.width = Math.max(1, Math.round(img.naturalWidth * ratio));
        canvas.height = Math.max(1, Math.round(img.naturalHeight * ratio));
        canvas.getContext("2d").drawImage(img,0,0,canvas.width,canvas.height);
        const data = canvas.toDataURL("image/webp", attempt ? 0.76 : 0.82);
        if (data.length <= budget && usable(data,true)) return data;
        ratio *= Math.min(0.8, 0.9 * Math.sqrt(budget / data.length));
      }
    } catch { /* show only the original caption */ }
  }
  globalThis.memoryHasMedia = node => Array.from(node.querySelectorAll(media)).some(el =>
    !el.closest(skip + ',[aria-hidden="true"],[contenteditable="true"],.avatar') &&
    el.checkVisibility({visibilityProperty:true,opacityProperty:true}));
  globalThis.memoryRich = (node, field) => {
    if (!node.querySelector(media + ",math,.katex,mjx-container,[data-math],.cm-content[data-language],pre,table,h1,h2,h3,h4,h5,h6," +
        "strong,b,mark,u,em,i,del,ol,ul,blockquote,code,kbd,hr,p+p,br")) return;
    let count = 0, remaining = 360000, images = 0;
    const attachments = [];
    const imageCount = Math.min(8, node.querySelectorAll("img").length);
    function visit(el, depth) {
      if (depth > 48 || ++count > 8000) throw Error();
      if (el.nodeType === 3) return el.data;
      if (el.nodeType !== 1 || el.matches(skip)) return;
      const tag = el.localName;
      const formulaWrapper = el.matches(".katex,mjx-container,[data-math]");
      if (!el.closest("math") && ((!formulaWrapper && el.getAttribute("aria-hidden") === "true") ||
          getComputedStyle(el).display === "none" ||
          (el.getClientRects().length && !el.checkVisibility({visibilityProperty:true})))) return;
      // KaTeX and MathJax often duplicate the expression for accessibility.
      if (formulaWrapper) {
        const formula = el.querySelector("math");
        if (formula) return visit(formula,depth+1);
        const tex = el.getAttribute("data-math") || el.getAttribute("aria-label");
        if (tex) return {tag:"tex",children:[tex]};
      }
      if (tag === "math") {
        const tex = el.querySelector('annotation[encoding="application/x-tex" i]')?.textContent.trim();
        if (tex && !el.querySelector("mi,mn,mo,mtext,ms"))
          return {tag:"tex",children:[tex]};
      }
      if (tag === "annotation" || tag === "annotation-xml") return;
      if (tag === "img" || el.matches(files)) {
        if (!el.getClientRects().length || !el.checkVisibility({visibilityProperty:true,opacityProperty:true})) return;
        const image = tag === "img";
        const name = image ? label(el.alt,"图片") :
          label(el.getAttribute("download") || el.getAttribute("data-file-name") || el.innerText,"附件");
        const item = {tag:image ? "img" : "file",name};
        const budget = Math.min(300000, Math.floor(remaining / Math.max(1, imageCount - images)));
        const data = image ? (++images <= 8 && picture(el,budget)) : inlineFile(el.getAttribute("href"));
        if (usable(data,image) && data.length <= remaining) {
          remaining -= data.length;
          item.data = data;
          attachments.push(item);
        }
        return item;
      }
      if (tag === "button" || tag === "a" && el.querySelector("img"))
        return Array.from(el.querySelectorAll(media), child => visit(child,depth+1)).filter(Boolean);
      if (el.matches(".cm-content[data-language]")) {
        const lines = Array.from(el.querySelectorAll(":scope > .cm-line"), line => line.textContent);
        if (lines.length) return {tag:"pre",children:[{tag:"code",children:[lines.join("\n")]}]};
      }
      if (tag === "pre") {
        const code = el.querySelector("code");
        if (code) return {tag,children:[{tag:"code",children:[code.innerText]}]};
      }
      const children = Array.from(el.childNodes, child => visit(child,depth+1)).flat().filter(Boolean);
      if (tag === "math" && (el.getAttribute("display") === "block" || el.closest(".katex-display")))
        return {tag,children,block:true};
      if (html.has(tag) || math.has(tag)) return {tag,children};
      if (tag === "div" && children.length) return {tag:"div",children};
      return children;
    }
    try {
      let tree = field ? Array.from(field.childNodes, child => visit(child,0)).flat().filter(Boolean) : [];
      if (tree.length && node.matches('user-query,[data-accepted-prompt-id],[data-message-author-role="user"]'))
        tree = [{tag:"div",lines:true,children:tree}];
      for (const item of node.querySelectorAll(media)) {
        if (field?.contains(item) || item.parentElement?.closest(files) ||
            item.closest(skip + ',[aria-hidden="true"],[contenteditable="true"],.avatar')) continue;
        const extra = visit(item,0);
        if (extra) tree.push(extra);
      }
      const size = () => new TextEncoder().encode(JSON.stringify(tree)).length;
      if (size() > 450 * 1024) for (const item of attachments) delete item.data;
      if (tree.length && size() <= 450 * 1024) return tree;
    } catch { /* excessive nesting or unsupported DOM: retain plain text */ }
  };

  globalThis.renderMemoryRich = (container, rich, ui = zh => zh) => {
    if (!Array.isArray(rich) || !rich.length) return false;
    const root = document.createElement("div");
    root.className = "memory-rich";
    let count = 0;
    function append(parent, item, depth) {
      if (depth > 48 || ++count > 8000) throw Error();
      if (typeof item === "string") return parent.append(item);
      const {tag, children, name, data} = item;
      let el;
      if (tag === "img" || tag === "file") {
        if (typeof name !== "string") throw Error();
        const rawName = (tag === "img" && name === "图片") || (tag === "file" && name === "附件") ? "" : name;
        const title = label(rawName, tag === "img" ? ui("图片", "Image") : ui("附件", "Attachment"));
        if (tag === "img" && usable(data,true)) {
          el = document.createElement("img");
          el.alt = title;
          el.loading = "lazy";
          el.src = data;
        } else if (tag === "file" && usable(data,false)) {
          el = document.createElement("a");
          const ext = /^data:application\/pdf;/i.test(data) ? ".pdf" :
            /^data:text\/csv;/i.test(data) ? ".csv" : ".txt";
          el.download = title.toLowerCase().endsWith(ext) ? title : title + ext;
          el.href = data;
          el.textContent = ui("下载附件 · ", "Download attachment · ") + title;
        } else {
          el = document.createElement("span");
          el.textContent = title + ui(" · 未保存原件", " · Original not saved");
        }
        el.className = "archive-media";
        el.dataset.mediaType = tag;
        el.dataset.mediaName = title;
      } else {
        if (html.has(tag) || tag === "div") el = document.createElement(tag);
        else if (math.has(tag)) el = document.createElementNS(mathNS,tag);
        else if (tag === "tex") el = document.createElement("code");
        else throw Error();
        if (tag === "math" && item.block === true) el.setAttribute("display","block");
        if (tag === "div" && item.lines === true) el.className = "archive-lines";
        if (!Array.isArray(children)) throw Error();
        for (const child of children) append(el,child,depth+1);
      }
      parent.append(el);
    }
    try {
      for (const item of rich) append(root,item,0);
      if (!root.textContent.trim() && !root.querySelector("img")) return false;
      container.append(root);
      return true;
    } catch { return false; }
  };
})();

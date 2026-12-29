"""Local file picker for importing history into an existing Memory archive."""
import locale
import os
from pathlib import Path
from queue import SimpleQueue
from threading import Thread

from .history import run
from .discovery import local_history_breakdown


def _is_chinese_ui(language=None):
    if language:
        low = str(language).strip().lower()
        if low == "en" or low.startswith("en-"):
            return False
        if low.startswith(("zh", "chinese")):
            return True
    try:
        from tools.web_archive import setup_windows
        return setup_windows._resolve_chinese(setup_windows.detect_installed_root(), language)
    except Exception:
        pass
    env = (os.environ.get("MEMORY_LANG") or "").strip().lower()
    if env == "en" or env.startswith("en-"):
        return False
    if env.startswith(("zh", "chinese")):
        return True
    if os.name == "nt":
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if isinstance(lang_id, int) and lang_id > 0:
                return (lang_id & 0x3FF) == 0x04
        except Exception:
            pass
    return (locale.getlocale()[0] or "").lower().startswith(("zh", "chinese"))


def show(language=None, *, parent=None):
    import tkinter as tk
    from tkinter import filedialog, ttk
    try:
        from tools.web_archive.ui_style import (
            add_header, apply_style, center_and_lift, enable_hidpi, hide_console_window, make_card,
        )
    except ImportError:
        enable_hidpi = None

    if enable_hidpi and parent is None:
        hide_console_window()
        enable_hidpi()
    chinese = _is_chinese_ui(language)

    def ui(zh, en):
        return zh if chinese else en

    names = ("ChatGPT", "Gemini", "Codex", "Claude Code", "Antigravity", "OpenCode")
    platforms = ("chatgpt", "gemini", "codex", "claude", "antigravity", "opencode")
    formats = (
        "conversations.json / ZIP", "Takeout · MyActivity.json / ZIP · JSON (id, title, messages)",
        "rollout-*.jsonl", "*.jsonl", "transcript_full.jsonl", ui("JSON 或 SQLite 数据库（无目录字段时包含所有主会话）",
                                  "JSON or SQLite (all main sessions if project paths are missing)"),
    )
    plan = []
    groups = []
    group_counts = {}
    last_errors = 0
    paths = []
    workspace = None
    busy = False
    root = tk.Toplevel(parent) if parent is not None else tk.Tk()
    root.withdraw()
    root.resizable(False, False)
    if parent is not None:
        root.transient(parent)
    if enable_hidpi:
        ui_ctx = apply_style(root, title=ui("Memory · 导入历史对话", "Memory · Import history"), chinese=chinese)
        pad = ui_ctx["px"](22)
        wrap_w = ui_ctx["wrap"](500)
    else:
        root.title(ui("Memory · 导入历史对话", "Memory · Import history"))
        ui_ctx = None
        pad = 24
        wrap_w = 490
    try:
        root.attributes("-topmost", True)
        root.after(300, lambda: root.attributes("-topmost", False))
    except tk.TclError:
        pass
    outer = ttk.Frame(root, padding=pad)
    outer.pack(fill="both", expand=True)
    if ui_ctx:
        add_header(outer, ui("导入历史对话", "Import history"),
                   ui("支持 ChatGPT / Gemini 导出包与四大编程工具的本地记录，保留项目、工作区与分支结构。",
                      "Import ChatGPT / Gemini exports or local coding transcripts while preserving projects, workspaces, and branches."),
                   ui_ctx)
        card_outer, frame = make_card(outer, ui_ctx["px"](16))
        card_outer.pack(fill="both", expand=True)
    else:
        frame = outer
    frame.columnconfigure(1, weight=1)

    def label(row, text="", **kw):
        if ui_ctx and "style" not in kw:
            kw["style"] = "Card.TLabel"
        widget = ttk.Label(frame, text=text, wraplength=wrap_w, **kw)
        widget.grid(row=row, column=0, columnspan=2, sticky="w", pady=5)
        return widget

    if not ui_ctx:
        label(0, ui("导入历史对话", "Import history"), font=("Microsoft YaHei UI", 15, "bold"))
    source = ttk.Combobox(frame, values=names, state="readonly")
    source.grid(row=1, column=0, columnspan=2, sticky="ew", pady=4)
    source.current(0)
    hint = label(2)

    def reset():
        plan.clear()
        groups.clear()
        group_counts.clear()
        projects.grid_remove()
        projects.delete(0, "end")
        confirmed.set(False)
        confirm.configure(state="disabled")
        save.configure(state="disabled")
        ready = paths and (source.current() < 2 or workspace)
        preview.configure(state="normal" if ready else "disabled")
        status.configure(text=ui("预览只统计数量，不写入对话。", "Preview counts before saving."))

    def switch(event=None):
        nonlocal workspace
        paths.clear()
        workspace = None
        index = source.current()
        hint.configure(text=formats[index])
        file_text.set(ui("可多选同一平台的文件", "Choose one or more files from this platform"))
        project.configure(state="normal" if index >= 2 else "disabled")
        destination.set(ui("当前网页资料库", "Current browser archive") if index < 2 else
                        ui("选择导入目标项目的目录", "Select the destination project directory"))
        reset()

    def choose_files():
        result = filedialog.askopenfilenames(parent=root, title=names[source.current()],
                                              filetypes=[(ui("所有文件", "All files"), "*")])
        if result:
            paths[:] = map(Path, result)
            count = ui(f"共 {len(paths)} 个文件", f"{len(paths)} file(s)")
            file_text.set(count + " · " + paths[0].name)
            reset()

    def choose_project():
        nonlocal workspace
        folder = filedialog.askdirectory(parent=root, mustexist=True)
        if folder:
            workspace = Path(folder)
            destination.set(str(workspace))
            reset()

    def field(row, title, command):
        button = ttk.Button(frame, text=title, command=command)
        button.grid(row=row, column=0, sticky="ew", pady=5)
        value = tk.StringVar(root)
        ttk.Entry(frame, textvariable=value, state="readonly", width=46).grid(
            row=row, column=1, sticky="ew", padx=(10, 0))
        return button, value

    files, file_text = field(3, ui("选择文件…", "Select files…"), choose_files)
    project, destination = field(4, ui("目标项目…", "Project…"), choose_project)
    label(5, ui("同时导入可用的图片和附件。记录保存在本机明文库，召回的片段可能发送给模型服务商。",
                "Available images and attachments are included. Local records are unencrypted. "
                "Model providers may receive recalled excerpts."))
    status = label(6)
    confirmed = tk.BooleanVar(root)
    consent = ui("我已核对所有文件中的账号和项目与导入目标一致，\n并同意同组客户端召回相关片段。",
                 "I verified the account and project in every file match this destination.\nAllow recall by clients in the same group.")
    confirm = ttk.Checkbutton(frame, text=consent, variable=confirmed,
                              command=lambda: save.configure(state="normal" if confirmed.get() else "disabled"))
    confirm.grid(row=8, column=0, columnspan=2, sticky="w", pady=8)

    projects = tk.Listbox(frame, height=5, width=68, selectmode="multiple", exportselection=False)
    projects.grid(row=7, column=0, columnspan=2, sticky="ew")
    def update_selected_summary():
        if not groups:
            return
        chosen = [groups[i] for i in projects.curselection()]
        keys = ("conversations", "imported", "skipped", "unchanged", "originals", "omitted")
        vals = tuple(sum(group_counts.get(g, {}).get(k, 0) for g in chosen) for k in keys)
        phase = ui(
            f"本地编程历史 · 已选 {len(chosen)}/{len(groups)} 项 · {last_errors} 项不可用",
            f"Local coding history · {len(chosen)}/{len(groups)} selected · {last_errors} unavailable",
        )
        detail = ui(
            "%d 个会话 · 新增 %d · 跳过 %d · 未变 %d\n原件 %d · 未保存 %d\n点击列表可勾选或排除项目，上方统计实时更新。",
            "%d conversations · %d new · %d skipped · %d unchanged\n%d originals · %d omitted\nClick rows to include or exclude projects; totals update live.",
        ) % vals
        status.configure(text=phase + " · " + detail)

    def selection_changed(event):
        confirmed.set(False)
        confirm.configure(state="normal" if projects.curselection() else "disabled")
        save.configure(state="disabled")
        update_selected_summary()

    projects.bind("<<ListboxSelect>>", selection_changed)

    def start(apply, scan=False):
        nonlocal busy
        if busy or (apply and not confirmed.get()):
            return
        busy = True
        index = source.current()
        args = platforms[index], list(paths), workspace
        automatic = scan or (apply and bool(plan))
        chosen = {groups[i] for i in projects.curselection()} if automatic and apply else set()
        selected = [item for item in plan if item[:2] in chosen] if apply else None
        projects.configure(state="disabled")
        for widget in (source, files, project, preview, confirm, save, auto):
            widget.configure(state="disabled")
        status.configure(text=ui("正在导入…", "Importing…") if apply else ui("正在预览…", "Previewing…"))
        result = SimpleQueue()

        def worker():
            try:
                if automatic:
                    counts, found, errors, breakdown = local_history_breakdown(selected)
                else:
                    counts, found, errors, breakdown = run(*args, apply=apply), [], 0, {}
                values = tuple(counts.get(key, 0) for key in ("conversations", "imported", "skipped", "unchanged",
                                                              "originals", "omitted"))
                result.put((values, "", found, errors, breakdown))
            except Exception:
                result.put((None, ui("请检查文件格式、账号绑定、项目自动记忆授权与资料库访问权限。",
                                   "Check the export format, account binding, project permissions and archive access."), [], 0, {}))

        def finish():
            nonlocal busy, last_errors
            if result.empty():
                root.after(80, finish)
                return
            busy = False
            values, error, found, errors, breakdown = result.get()
            auto.configure(state="normal")
            projects.configure(state="normal")
            source.configure(state="readonly")
            files.configure(state="normal")
            project.configure(state="normal" if index >= 2 else "disabled")
            reset()
            if values is None:
                status.configure(text=ui("无法处理文件。", "Could not process files. ") + error)
                return
            phase = ui("已导入", "Imported") if apply else ui("预览", "Preview")
            if automatic:
                last_errors = errors
                plan.extend(found)
                group_counts.update(breakdown)
                projects.delete(0, "end")
                groups.extend(sorted({(app, work) for app, work, path in plan}))
                for app, work in groups:
                    c = group_counts.get((app, work), {})
                    label = ui(
                        f"{names[platforms.index(app)]} · {work.name} · 新增 {c.get('imported', 0)} · 原件 {c.get('originals', 0)} ({work})",
                        f"{names[platforms.index(app)]} · {work.name} · {c.get('imported', 0)} new · {c.get('originals', 0)} originals ({work})",
                    )
                    projects.insert("end", label)
                if plan and not apply:
                    projects.selection_set(0, "end")
                    projects.grid()
                    update_selected_summary()
                    if values[1] or values[4]:
                        confirm.configure(state="normal")
                    return
                if apply:
                    plan.clear()
                    groups.clear()
                    group_counts.clear()
                phase = ui(f"本地编程历史 · {phase} · {errors} 项不可用",
                           f"Local coding history · {phase} · {errors} unavailable")
            detail = ui("%d 个会话 · 新增 %d · 跳过 %d · 未变 %d\n原件 %d · 未保存 %d",
                        "%d conversations · %d new · %d skipped · %d unchanged\n%d originals · %d omitted") % values
            status.configure(text=phase + " · " + detail)
            if not apply and (values[1] or values[4]):
                confirm.configure(state="normal")

        Thread(target=worker, daemon=True).start()
        root.after(80, finish)

    actions = ttk.Frame(frame, style="Card.TFrame" if ui_ctx else "TFrame")
    actions.grid(row=9, column=0, columnspan=2, sticky="e", pady=(10, 0))
    auto = ttk.Button(actions, text=ui("自动查找编程历史", "Find local coding history"),
                      command=lambda: start(False, scan=True))
    auto.pack(side="left", padx=8)
    preview = ttk.Button(actions, text=ui("预览", "Preview"), command=lambda: start(False))
    preview.pack(side="left", padx=8)
    save = ttk.Button(actions, text=ui("确认导入", "Import"), command=lambda: start(True))
    save.pack(side="left")
    source.bind("<<ComboboxSelected>>", switch)
    root.protocol("WM_DELETE_WINDOW", lambda: root.bell() if busy else root.destroy())
    switch()
    if ui_ctx:
        center_and_lift(root)
    else:
        root.deiconify()
        root.lift()
        root.focus_force()
    if parent is not None:
        try:
            root.grab_set()
        except tk.TclError:
            pass
        parent.wait_window(root)
    else:
        root.mainloop()

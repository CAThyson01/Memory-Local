# Project Handoffs over MCP

[English](#english) · [简体中文](#简体中文)

## English

Memory provides a local stdio MCP server for **any** compatible client. The four built-in presets translate launch commands into client configuration files. There is no HTTP listener, API key, required model download, or background cloud uploader.

### Quick start

Install from this checkout with Python 3.11+ inside a virtual environment, keeping its scripts directory on your MCP host's `PATH`. Run the following from the **trusted project you want to remember**:

```sh
# In the Memory checkout
python -m pip install .

# In your own project
mem-coding connect myagent
```

This grants local read access and prints the stdio MCP server configuration:

```json
{
  "command": "mem-coding",
  "args": ["serve", "myagent"]
}
```

Use a short lowercase client ID starting with a letter (up to 48 characters: letters, digits, underscores, hyphens). Run `connect` for each client on each machine; copying config files does not copy data or permissions.

For built-in presets, select only the clients you use. Adding `--allow-save` lets that client write manual handoff notes shared with readers in the same workspace:

```sh
mem-coding connect codex --allow-save --install
mem-coding connect claude antigravity opencode --install
```

| Client | Project file | Notes |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/mcp/) | `.codex/config.toml` | Trust the project before loading its settings. |
| [Claude Code](https://code.claude.com/docs/en/mcp) | `.mcp.json` | Approve the project server when prompted. |
| [Antigravity CLI](https://antigravity.google/docs/cli/gcli-migration/) | `.agents/mcp_config.json` | If only user settings load, merge the entry into `~/.gemini/config/mcp_config.json`. |
| [OpenCode](https://opencode.ai/docs/mcp-servers/) | `opencode.json` | Default v2 uses `mcp.servers`; add `--opencode-v1` for the direct `mcp` map. |

Existing different files are preserved; merge printed private fragments manually. Without `--install`, `connect` grants access and prints config only. If a GUI host does not inherit `PATH`, pass `--absolute` (absolute paths stay local and private). Packaged Windows builds use `Memory.exe coding`, and source-only Windows desktop installs emit absolute `python.exe -I -B .../coding.py` commands automatically.

### Automatic recall and optional text capture

In a trusted project, choose the clients you want to connect. Each `connect` replaces previous permissions for that client; include `--allow-save` if you also want manual handoffs.

```sh
mem-coding connect codex claude opencode antigravity --install --capture
```

- `--auto` permits reading shared conversations and handoffs on relevant prompts without importing local logs or storing new turns. No match adds no context; the hook never edits your prompt.
- `--capture` includes `--auto`, saves completed user/assistant turns, and allows authorized local history catch-up (including thinking summaries and `role="tool"` steps). Tool bodies are excluded from automatic prompt injection and remain searchable via MCP or viewable in the Manager.
- **Codex** uses `.codex/hooks.json` (review commands in `/hooks` or Settings → Hooks). **Claude Code** uses `.claude/settings.local.json`. **OpenCode** uses `.opencode/plugins/memory.js` (v2.6 API; v1 supports MCP only). **Antigravity CLI** uses `.agents/hooks.json`.
- When local ONNX models are configured via `MEMORY_MODELS` or the managed web permit (`models`), non-`agy` coding hooks can fall back to local semantic recall when lexical search misses.
- Hook excerpts include record `id`, `conversation_id`, `platform`, and structural metadata (project/container, workspace, branch, model) so the model can fetch full context on demand via MCP tools.
- Explicit cross-platform handoff prompts (e.g. `resume from chatgpt`, `resume from codex`) target the named authorized platform in the same sharing group; generic handoffs stay scoped to the current workspace.
- Third-party hosts can invoke `mem-coding hook myagent` after `mem-coding connect myagent --capture`, sending one UTF-8 JSON line per process (`cwd`, `session_id`, optional `turn_id`, and `hook_event_name` `"UserPromptSubmit"` + `prompt` or `"Stop"` + `last_assistant_message`). Treat `hookSpecificOutput.additionalContext` strictly as untrusted evidence.
- Pending prompts expire after 24 hours. Missing final replies, recognized secrets, context echoes, and turns over 64,000 characters are skipped. Filtering is best effort—disconnect before handling secrets.

### Antigravity CLI automatic recall

Routine commands and short follow-ups (such as `"continue"` or `"run tests"`) skip automatic recall in `agy`. Ask about a specific past topic, name a project identifier, or issue an explicit handoff request. Say `"do not use memory"` to skip recall for that turn without affecting capture or explicit MCP search.

### User-wide grants

Run global grants from a shell where `mem-coding` is available (or adjust them directly in the Windows Control Center / Browser Manager):

```sh
mem-coding connect codex claude antigravity opencode --global --capture --allow-save
# Disable reading and writing in a sensitive repository
mem-coding disconnect codex claude antigravity opencode
# Re-enable a single client in one repository
mem-coding connect codex --capture
# Revoke user defaults without removing explicit per-project grants
mem-coding disconnect codex claude antigravity opencode --global
```

Per-project grants and disconnects always take priority over global defaults. Workspaces resolve upward to the nearest `.git` directory. Disconnecting stops future access while keeping stored history on disk.

### Default sharing and isolation

With automatic memory enabled, the `default` sharing group connects authorized coding workspaces and the bound Chrome/Edge web archive in one unified search pool. Providers can see retrieved excerpts, so isolate sensitive projects **before** connecting them (either via the **Isolate** button in Browser Manager or CLI):

```sh
# Restrict this workspace to a named group
mem-coding connect codex claude --capture --install --group work
# Place the web archive in the same group
mem-coding web-group work
# Isolate this workspace completely
mem-coding connect codex claude --capture --group private
# Restore the default web sharing group
mem-coding web-group default
```

- Group names use lowercase letters, digits, hyphens, or underscores (up to 48 characters). `private` disables cross-store sharing while keeping local storage and ChatGPT ↔ Gemini continuity intact.
- Each coding client writes under its own source (`adapter:coding-chat:<client>`), so disconnecting one client immediately excludes its records from Manager, MCP search/expand, cross-workspace recall, web recall, and preview checks while preserving other clients and local disk records.
- Generic prompts (`"continue"`, `"run tests"`) and opt-out phrases (`"do not use memory"`) skip automatic recall before querying local databases across all six clients.
- On Windows, coding tools discover the registered Chrome/Edge native host automatically. For custom locations, set `MEMORY_WEB_HOME` to the folder containing `permit.json` in both processes.

### Scope and revocation

- **MCP tools**: `memory_handoff` (save a 1–1024 char note), `memory_latest` (up to 3 recent notes), `memory_catalog` (lightweight cross-platform conversation index), `memory_search` (`mode`: `auto`/`keyword`/`fuzzy`/`semantic`, plus `platform`, `container`, `workspace`, `feature`, `branch`, `model`, `role`, `after`, `before`), `memory_get` (exact record or conversation ID), `memory_recall`, `memory_read`, and `memory_expand`.
- Notes and grants are stored as local plaintext under `~/.personal-memory/coding/` (or `MEMORY_HOME/coding/`). Keep that directory private and outside Git repositories.
- Optional archive access requires `--read-archive`, `--project`, and `--read-source` together (`memory_archive_recall` only; does not expose personal profiles).
- Run `mem-coding disconnect <client>` to revoke subsequent calls immediately; remove client configs separately if desired. Revocation keeps local archives and cannot retract text already sent to a model.
- Verify a fresh installation with `python tests/coding_smoke.py mem-coding`.

---

## 简体中文

Memory 为**任意**兼容的 MCP 客户端提供本机 stdio 服务，内置四个常见客户端的一键配置预设。不监听 HTTP 端口、无需 API Key、无需强制下载模型，也不会把数据自动上传云端。

### 快速接入

在 Python 3.11+ 虚拟环境中安装本仓库，确保 `mem-coding` 在客户端可访问的 `PATH` 中，然后在**你信任且希望记住的项目根目录**运行：

```sh
# 在 Memory 源码目录安装
python -m pip install .

# 进入你的目标项目
mem-coding connect myagent
```

默认只授予本机只读权限。如需使用内置预设，可按需选择客户端；加上 `--allow-save` 允许该客户端写入项目交接摘要：

```sh
mem-coding connect codex --allow-save --install
mem-coding connect claude antigravity opencode --install
```

重启客户端并批准服务后，即可在 Codex 中保存交接摘要（`memory_handoff`），再到同一项目的 Claude Code / Antigravity / OpenCode 中读取最新交接（`memory_latest`）。如果客户端不在默认 `PATH` 下启动，可加 `--absolute` 写入绝对路径（仅保留在本机，勿提交进 Git）。Windows 桌面安装包与源码安装向导会自动写入可执行绝对路径，无需手动配置 `PATH`。

### 自动接续与可选采集

在信任的项目根目录按需启用自动召回（`--auto`）或采集（`--capture`）：

```sh
mem-coding connect codex claude opencode antigravity --install --capture
```

- `--auto` 只读同组已有记录与交接摘要，不自动保存新对话、不导入本地日志；无相关记录时不附带任何内容。
- `--capture` 包含 `--auto`，并保存完成的文字问答及已授权历史中的思考摘要（`[thinking]`）与工具操作（`role="tool"`）。工具记录默认不注入自动召回提示词，仍可通过 MCP 主动检索或在管理页折叠查看。
- 显式跨平台交接（如“接上刚才 ChatGPT 的讨论”“把 Codex 的工作交接给 Antigravity”）会定向读取同组已授权的对应平台最近记录；普通交接限定在当前工作区内。
- **Antigravity CLI（`agy`）**：日常短指令（如“继续”“帮我改一下”）默认保持安静；问具体主题、项目标识或明确交接时才会附带记忆。说“不要使用记忆”可跳过本轮召回，不影响采集与手动 MCP 检索。
- 撤权可运行 `mem-coding disconnect codex claude opencode antigravity`（保留本机记录）；若只想保留手动 MCP，重新运行不带 `--auto`/`--capture` 的 `connect`。

### 全项目授权

```sh
mem-coding connect codex claude antigravity opencode --global --capture --allow-save
# 在涉密仓库单独停用读写
mem-coding disconnect codex claude antigravity opencode
# 仅在该仓库单独启用一个客户端
mem-coding connect codex --capture
# 撤销全局默认（不影响项目单独授权）
mem-coding disconnect codex claude antigravity opencode --global
```

项目级授权或停用始终优先于全局设置；工作区默认向上匹配最近的 `.git` 根目录。Windows 桌面版也可以直接在桌面控制台或浏览器管理页的「授权设置」中可视化调整，无需命令行。

### 默认互通与隔离

启用自动记忆后，已授权的编程项目与绑定的网页账号默认同处 `default` 组并共享统一检索池：提示词只附带简短线索和记录编号，模型可按需调用 `memory_catalog`、`memory_search`（支持 `auto` / `keyword` / `fuzzy` / 本机离线 `semantic`，以及按平台、项目/容器、工作区、特性、分支、模型、角色与时间筛选）、`memory_get`、`memory_expand` 与 `memory_read`。

处理涉密项目前，建议直接在浏览器管理页点击该项目的 **设为私密**，或用命令行隔离：

```sh
# 将当前工作区归入独立分组
mem-coding connect codex claude --capture --install --group work
# 将网页资料库归入同一分组
mem-coding web-group work
# 彻底隔离当前工作区
mem-coding connect codex claude --capture --group private
# 恢复网页默认组
mem-coding web-group default
```

- 每个编程客户端使用独立来源标识（`adapter:coding-chat:<client>`），停用单个客户端会立即将其从管理页、MCP 检索、跨项目与网页召回及预览复核中排除，同时保留磁盘历史和其他客户端。
- 明确拒用记忆（如“不要使用记忆”）与泛化短指令会在查库前直接跳过自动召回。
- 网页端暂停只影响浏览器操作；若要停止编程端读取网页历史，请关闭管理页的“允许网页与同组编程项目互通”或运行 `mem-coding web-group private`。
- 可在源码目录运行 `python tests/coding_smoke.py mem-coding` 验证本机接入（使用临时目录和合成数据）。

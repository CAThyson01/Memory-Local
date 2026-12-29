# Import Conversation History

[English](#english) · [简体中文](#简体中文)

## English

### Auto-sync and local coding history

When you enable any coding tool (**Codex**, **Claude Code**, **Antigravity**, **OpenCode**) in **Settings** or click **Sync local coding history**, Memory incrementally scans authorized workspaces and imports local coding transcripts into the same unified search pool as live messages.

To pick projects individually, open **Conversations → Import history → Find local coding history**. Review the four coding clients and their detected workspaces, toggle projects on or off with live totals, confirm consent, and choose **Import**.

- Automatic catch-up requires capture permission (`--capture`). Read-only (`--auto`) grants, disabled projects, and unresolved workspaces are skipped.
- Explicit per-project grants always take priority over global defaults. Each file and workspace is imported independently so partial failures can be retried.
- **Codex** imports follow session boundaries and project metadata, keeping embedded parent headers linked to their fork. **Claude Code** splits by each message's workspace and session ID so a multi-project session lands separately in each project.

### Select files manually

Open **Conversations → Import history** in the Memory Manager, or run `Memory.exe history`. Choose one platform, select one or more local files (plus the destination workspace for coding tools), review the preview counts and source ownership, then confirm to write.

- Web imports require continuous mode and management permission; Gemini imports require a bound Gemini account.
- Coding imports require automatic memory enabled for the target workspace.

| Platform | Example input |
| --- | --- |
| ChatGPT | Export ZIP or `conversations.json`, `conversations-*.json` |
| Gemini | Google Takeout Gemini activity `MyActivity.json` or ZIP (JSON format) |
| Codex | `~/.codex/sessions/.../rollout-*.jsonl` or `~/.codex/archived_sessions/` |
| Claude Code | `~/.claude/projects/<project>/*.jsonl` |
| Antigravity CLI | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl` or `transcript.jsonl` |
| OpenCode | Single-session export JSON or read-only database (e.g. `~/.local/share/opencode/opencode.db`) |

`~` refers to your user home directory; exact paths vary by tool version and OS. Export files cannot cryptographically prove account ownership, so verify the account before importing. OpenCode JSON and database imports validate project paths against the selected workspace (allowing subdirectories of the same Git repository while rejecting foreign paths); prefer single-session JSON when a database omits path fields.

### Scope, structure, and privacy

- Imports preserve user and assistant text, platform-native structures (**ChatGPT Projects**, **Gemini Gems**, coding workspaces, branches, models, `[thinking]` summaries, and `role="tool"` activity such as commands, file edits, and outputs), embedded originals, and files explicitly referenced inside ZIP exports.
- `role="tool"` entries pass through best-effort secret filtering and are excluded from automatic prompt injection so prompts stay quiet, while remaining searchable through explicit MCP queries and viewable as collapsible steps in the Manager.
- Original attachments support PNG, JPEG, GIF, WebP, PDF, TXT, and CSV (up to 8 files and 1 MiB per message; 100 MiB per archive). Reimporting fills missing originals; external URLs and filesystem paths inside chat text are never fetched.
- Reimporting a newer or branch-switched ChatGPT export updates the active branch, keeps earlier revisions, and ignores older or truncated snapshots. Gemini activities without a thread ID are stored separately.
- Revoked turns stay excluded across both live capture and history reimports for the same source and session without globally blocking identical text in unrelated conversations.
- Existing archives upgraded from earlier versions can run `mem backfill` (or sync automatically on upgrade) to populate structural metadata idempotently while keeping unrecoverable legacy records compatible.
- Storage is local plaintext. Clients in the same sharing group can retrieve relevant excerpts; review [Privacy and data flow](PRIVACY.md) and [MCP sharing settings](CODING.md#default-sharing-and-isolation) first.

### CLI

After installing the Python package, commands preview by default; add `--apply` to write changes.

```sh
mem-history chatgpt conversations.json
mem-history claude transcript.jsonl --workspace .
mem-history claude transcript.jsonl --workspace . --apply
mem backfill --dry-run
mem backfill
```

Supported platform names: `chatgpt`, `gemini`, `codex`, `claude`, `antigravity`, `opencode`.

---

## 简体中文

### 自动同步与查找编程历史

在 **授权设置** 开启任意编程工具（**Codex**、**Claude Code**、**Antigravity**、**OpenCode**）或点击 **同步本机编程历史** 后，Memory 会自动扫描已授权项目的本地历史并增量入库，与实时对话放进同一个搜索池同等检索。

如需逐项挑选，可在 **对话记录 → 导入历史 → 自动查找编程历史** 中查看检测到的四个工具及对应项目，自由勾选排除并查看实时统计，确认授权后点击 **确认导入**。

- 自动补录需要采集权限（`--capture`）；只读授权（`--auto`）、已关闭项目或无法确认归属的目录会跳过。
- 单独设置过的项目授权优先于全局开关；每个文件和项目独立写入，部分失败可重试。
- **Codex** 按会话元数据和项目拆分，分支开头嵌入的父会话标识保留在分支下；**Claude Code** 按每条消息的工作目录和会话编号拆分，跨项目会话会分别归入各自项目。

### 手动选择文件

在 Memory 管理页打开 **对话记录 → 导入历史**，或运行 `Memory.exe history`。选择平台和一个或多个本地文件（编程工具另需选择目标项目目录），先核对预览数量、来源账号和项目归属，确认后再写入。

- 网页导入需启用连续采集与管理权限；Gemini 需先绑定账号。
- 编程导入需在目标项目已启用自动记忆。

| 平台 | 文件示例 |
| --- | --- |
| ChatGPT | 导出 ZIP 或 `conversations.json`、`conversations-*.json` |
| Gemini | Google Takeout 中的 Gemini 活动 `MyActivity.json` 或 ZIP（仅 JSON 格式） |
| Codex | `~/.codex/sessions/.../rollout-*.jsonl` 或 `~/.codex/archived_sessions/` |
| Claude Code | `~/.claude/projects/<project>/*.jsonl` |
| Antigravity CLI | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl` 或 `transcript.jsonl` |
| OpenCode | 单会话导出 JSON 或只读数据库（如 `~/.local/share/opencode/opencode.db`） |

`~` 表示当前用户主目录，实际路径随工具版本和系统变化。导出包本身无法加密证明所属账号，导入前请自行核对账号。OpenCode 单会话 JSON 与数据库包含项目路径时均会按目标工作区校验（支持同一 Git 仓库子目录，拒绝其他项目路径）；若数据库缺少路径字段，建议优先选择单会话 JSON。

### 范围、结构与隐私

- 导入会保留用户与助手文字、各平台特色结构（**ChatGPT 项目结构**、**Gemini Gem**、编程工作区、代码分支、模型名、`[thinking]` 思考摘要以及命令/改文件/输出等 `role="tool"` 操作记录）、记录内嵌原件及 ZIP 内明确引用的文件。
- `role="tool"` 记录会先经过敏感词过滤，且默认不注入自动召回提示词，保持静默的同时支持 MCP 主动检索与管理页折叠查看。
- 上传原件支持 PNG、JPEG、GIF、WebP、PDF、TXT、CSV（单条最多 8 个、合计 1 MiB，单库上限 100 MiB）；重新导入可补齐缺失原件，绝不会抓取聊天文本里的外部链接或本机路径。
- 重新导入较新或切换分支的 ChatGPT 导出包会更新当前活动分支、保留旧修订，并忽略更旧或截断的快照；无会话编号的 Gemini 活动会分开保存。
- 已撤销的回合按来源与会话跨实时采集和历史导入同步生效，不会误伤其他会话里碰巧相同的文字。
- 从旧版升级的资料库会在升级时自动（或手动运行 `mem backfill`）幂等补全结构元信息，无法补全的历史记录继续保持兼容。
- 资料库为本机明文保存，同组客户端可能将相关片段发送给模型；使用前请阅读[隐私与数据流](PRIVACY.md)与[共享设置](CODING.md#默认互通与隔离)。

### 命令行

安装 Python 包后默认只预览，确认写入请加 `--apply`。

```sh
mem-history chatgpt conversations.json
mem-history claude transcript.jsonl --workspace .
mem-history claude transcript.jsonl --workspace . --apply
mem backfill --dry-run
mem backfill
```

支持的平台参数：`chatgpt`、`gemini`、`codex`、`claude`、`antigravity`、`opencode`。

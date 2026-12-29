# 导入历史对话 / Import conversation history

## 自动同步与查找编程历史 / Auto-sync & find local coding history

在 **授权设置** 开启任意编程工具（Codex、Claude Code、Antigravity、OpenCode）时，或点击 **一键同步本机编程历史**，Memory 会自动扫描已授权项目的本机编程历史并增量写入，与实时对话放进同一个搜索池中同等检索。如需逐项挑选，仍可在 **对话记录 → 导入历史** 点击 **自动查找编程历史**。Memory 在本机查找四个编程工具的历史，按平台和原项目列出。默认全选，点击可排除项目并实时更新已选统计，勾选确认后点 **确认导入**。无法确定原项目、项目已关闭或未获采集权限的记录会跳过。只读授权 `--auto` 不会自动补录。每个文件和项目单独写入，部分失败可以重试。关闭全局开关不会取消项目单独授权。

Enabling a coding tool in **Settings** or clicking **Sync local coding history** incrementally imports authorized local coding histories directly into the active unified search pool (treated identically to live messages). For per-project selection, choose **Conversations → Import history → Find local coding history**. Review the four coding clients and their original projects. Click to include or exclude rows with live selected totals, check consent and select **Import**. Automatic catch-up requires capture permission. Unresolved projects, disabled projects and read-only grants are skipped. Explicit project grants override global defaults. Files are processed independently for each project and can be retried.

Codex 按会话元数据和项目拆分，分支开头嵌入的父会话标识保留在分支下。Claude Code 按每条消息的工作目录和会话编号拆分。同一会话跨项目时，各项目只保存自己的部分。

Codex uses session boundaries and project metadata, keeping embedded parent headers with their fork. Claude Code uses each message’s workspace and session ID. A session spanning projects appears separately in each project.

## 手动选择文件 / Select files manually

在 Memory 管理页打开 **对话记录 → 导入历史**，或运行 `Memory.exe history`。选择一个平台和一个或多个本地文件，编程工具还要选择目标项目文件夹。先预览数量，核对来源账号和项目，确认后才写入。网页端需启用连续采集和管理权限，Gemini 需先绑定账号。编程工具需在该项目启用自动记忆。

Open **Conversations → Import history** or run `Memory.exe history`. Select one platform, local files and, for coding tools, the destination workspace. Preview counts before confirming. Enable managed continuous web memory and bind Gemini first. Coding imports require automatic memory in the selected workspace.

| 平台 / Client | 文件示例 / Example input |
| --- | --- |
| ChatGPT | 导出 ZIP 或 / Export ZIP or `conversations.json`, `conversations-*.json` |
| Gemini | Google Takeout 中的 Gemini 活动 JSON 或 ZIP / Gemini activity `MyActivity.json` or ZIP, JSON format only |
| Codex | `~/.codex/sessions/.../rollout-*.jsonl` 或 / or `~/.codex/archived_sessions/` |
| Claude Code | `~/.claude/projects/<project>/*.jsonl` |
| Antigravity CLI | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl` 或 / or `transcript.jsonl` |
| OpenCode | 单会话导出 JSON 或只读数据库 / Session export JSON or read-only database, e.g. `~/.local/share/opencode/opencode.db` |

`~` 表示用户主目录。文件位置随版本和配置变化。导出文件无法可靠证明所属账号。OpenCode 单会话 JSON 与数据库包含项目路径时均会按目标工作区校验（支持同一 Git 仓库子目录，拒绝其他项目或外部缺失路径），缺少路径信息的数据库可能包含多个项目，建议优先选择单会话 JSON。

`~` means your home directory. Locations vary. Verify account ownership yourself. Both OpenCode single-session JSON and database imports validate available project paths against the selected workspace (allowing subdirectories of the same Git repo and rejecting foreign or external missing paths). Databases without path fields may include multiple projects. Prefer individual JSON exports.

## 范围与隐私 / Scope and privacy

- 导入用户与助手的文字、编程工具的本地操作记录（工具调用、文件修改、命令结果与中间说明，按 `role="tool"` 经敏感词过滤后入库，不干扰自动召回但支持 MCP 精确检索与管理页折叠查看）、记录内嵌的原件和 ZIP 中明确引用的文件。支持 PNG、JPEG、GIF、WebP、PDF、TXT、CSV。每条消息最多 8 个文件，共 1 MiB，每个库原件上限 100 MiB。重新导入可补齐缺失原件。不会读取聊天中指向外部的路径或网址。ChatGPT 导入较新快照或切换分支后会更新当前活动分支、保留旧修订并忽略更旧或截断的导出。没有会话编号的 Gemini 活动分开保存。
- 已导入和已撤销的消息按来源、会话与回合标识跨实时采集和历史导入路径生效，不同会话中碰巧相同的文字不会被全局屏蔽。与实时记录重叠时只补能确定的早期部分。预览会跳过部分敏感内容，无法保证识别所有隐私信息。
- 对话列表统一展示网页记录和同组已授权的编程记录，优先显示原会话标题或首条用户原话和真实聊天日期，支持按平台筛选、搜索、一键存为个人记忆和下载原件。编程记录保留在项目库。本地明文保存，同组客户端可能把相关片段发送给模型。请先检查[共享设置](CODING.md)。
- User and assistant text, embedded originals and files referenced inside the ZIP are supported. Reimport to fill missing originals. PNG, JPEG, GIF, WebP, PDF, TXT and CSV are limited to 8 files and 1 MiB total per message, 100 MiB per archive. External paths and URLs are never fetched. Reimporting a newer or branch-switched ChatGPT export updates the active branch, preserves previous revisions and ignores older or truncated snapshots. Gemini activities without a thread ID stay separate.
- Revoked turns stay excluded across both live capture and history import paths for the same source and session without globally blocking matching text in other sessions. Overlapping live sessions only receive identifiable earlier history. Sensitive text filtering is best effort.
- Search, filter, save excerpts as personal memories and download originals across web and authorized coding conversations in the same sharing group. Conversation rows prefer original titles or opening user lines and actual chat dates. Coding conversations remain in their project archives. Storage is local plaintext. Clients in the same sharing group can send relevant excerpts to models. Check [sharing settings](CODING.md) first.

## 命令行 / CLI

安装 Python 包后默认只预览。确认后加 `--apply`。After installing the Python package, preview first and add `--apply` to write.

```sh
mem-history chatgpt conversations.json
mem-history claude transcript.jsonl --workspace .
mem-history claude transcript.jsonl --workspace . --apply
```

平台参数 / Platform names — `chatgpt`, `gemini`, `codex`, `claude`, `antigravity`, `opencode`.

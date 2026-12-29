# Project handoffs over MCP

Memory provides a local stdio MCP server for **any** compatible client. The four presets only translate a launch command into client configuration. There is no HTTP listener, API key, model download or background log collector.

### Antigravity CLI · 自动召回

agy 的普通指令和「继续」等简短追问默认不附加记忆。需要历史时请说清主题，例如「之前海棠计划的主题色是什么？」或直接查询具体项目标识。自动召回最多提供一条相关的用户原话，可带简短的标签式回答。写明「不要使用记忆」可跳过本轮自动召回。此设置不影响采集或手动 MCP 搜索。

Routine instructions and short follow-ups skip automatic recall. Ask about a specific past topic or look up a project key. The hook supplies at most one matching user excerpt, optionally with a short label as the reply. Say “do not use memory” to skip automatic recall for that turn. Capture and manual MCP search remain independent.

## Quick start · 快速接入

Install from this checkout with Python 3.11+ in a virtual environment. Keep the environment's executable directory on the MCP host's PATH. Run the following commands from the **trusted project you want to remember** after installation.

```sh
# In the Memory checkout
python -m pip install .

# In your own project
mem-coding connect myagent
```

This grants local read access and prints the launch specification for your client's stdio server settings.

```json
{
  "command": "mem-coding",
  "args": ["serve", "myagent"]
}
```

Use a short lowercase client ID starting with a letter, with up to 47 further letters, digits, underscores or hyphens. Start the process in the project root. Run connect for each client on each machine. Copying a configuration does not copy data or permissions.

For the supplied presets, select only the clients you use. A writer can share notes with readers of the same workspace.

```sh
mem-coding connect codex --allow-save --install
mem-coding connect claude antigravity opencode --install
```

| Client | Project file | Details |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/mcp/) | `.codex/config.toml` | Trust the project before loading its settings. |
| [Claude Code](https://code.claude.com/docs/en/mcp) | `.mcp.json` | Approve the project server when prompted. |
| [Antigravity CLI](https://antigravity.google/docs/cli/gcli-migration/) | `.agents/mcp_config.json` | If only user settings load, merge the entry into `~/.gemini/config/mcp_config.json` locally. |
| [OpenCode](https://opencode.ai/docs/mcp-servers/) | `opencode.json` | Default v2 uses `mcp.servers`. Add `--opencode-v1` for the direct `mcp` map. |

Existing different files are preserved. Merge the printed private fragment path's server entry manually. Without `--install`, connect grants access and prints config only. Use one ID per invocation for machine-readable output. Review all project config before trusting it. If the host cannot find the command or launches from a subdirectory, add `--absolute` when connecting. Absolute settings include local paths and must stay private. The optional Windows build uses `Memory.exe coding` in place of `mem-coding` and always emits absolute settings. Keep the executable in place.

安装后进入目标项目，按需运行上面的命令。默认只读，只有带 `--allow-save` 的客户端能保存摘要。重启客户端并批准服务后，在 Codex 说「用 memory_handoff 保存项目进度、测试结果和下一步」，再到同一项目的 Claude Code 说「用 memory_latest 读取上次交接」。客户端也可主动调用工具，是否在首答前调用由宿主和模型决定。默认不采集对话。

## Automatic recall and optional text capture · 自动接续

Install the Python package first and ensure `mem-coding` is on the host's PATH. In a trusted project, choose the clients you use. Each connect replaces previous permissions for that client. Repeat `--allow-save` if you also want manual handoffs.

```sh
mem-coding connect codex claude opencode antigravity --install --capture
```

- `--auto` permits reading shared project conversations as well as handoffs. By itself it does not authorize importing local logs. On a related prompt the hook adds a short, separately labelled excerpt before the model responds. No match produces no extra context. The hook never edits the user's text. Hosts may display hook activity. Returned text can reach the host's model provider.
- `--capture` includes `--auto` and stores user prompts and final assistant text for completed turns. Authorized history catch-up can also store local tool activity, including commands, file changes and results. You can review these in the manager or retrieve them explicitly. Automatic excerpts skip tool bodies. This shares the conversation with other eligible clients in the sharing group. Only enable this in projects suitable for sharing. The default and `--allow-save` alone do not authorize conversation capture.
- [Codex](https://developers.openai.com/codex/hooks/) uses `.codex/hooks.json`. Review both commands with `/hooks` or Settings → Hooks. Untrusted definitions are skipped. [Claude Code](https://code.claude.com/docs/en/hooks) uses `.claude/settings.local.json`. Older versions can recover the final reply from the matching session transcript.
- [OpenCode](https://opencode.ai/docs/plugins/) uses the bundled `.opencode/plugins/memory.js` plugin for the 2.6 API. Review the file and restart the host. The v1 preset only supports MCP. [Antigravity CLI](https://antigravity.google/docs/hooks/) uses `.agents/hooks.json` for both first-invocation recall and completed turns. The adapter checks the active conversation ID and prompt before pairing the final reply.
- Existing conflicting files are never overwritten. Merge the corresponding private fragments before using the host. Run the host at the registered project root. Both PATH installs (`mem-coding`) and the packaged Windows executable (`Memory.exe coding`) support `--install --capture`; the desktop executable writes its own absolute path into hook commands.
- When local ONNX models are configured via `MEMORY_MODELS` or the managed web permit (`models`), non-`agy` coding hooks can fall back to local semantic recall when lexical search misses. Hook excerpts include record `id`, `conversation_id`, `platform` and a concise hint so the model can fetch deeper context on demand via MCP tools.
- Third-party hosts can run `mem-coding hook myagent` in the registered workspace after `mem-coding connect myagent --capture`. Send one UTF-8 JSON line per process with `cwd`, `session_id`, optional matching `turn_id`, and either `hook_event_name="UserPromptSubmit"` plus `prompt`, or `hook_event_name="Stop"` plus `last_assistant_message`. Use only `hookSpecificOutput.additionalContext` from a nonempty response as untrusted history. Send turns sequentially per session.
- The local database stages the pending prompt until Stop or replacement. Stale pending entries are purged on the next capture submission after 24 hours. Missing final text, recognized secrets, context echoes and messages above 64,000 characters are skipped. Filtering cannot guarantee removal of sensitive information. Antigravity and older Claude versions can read up to the last 1 MiB of a validated local transcript. Only visible text is selected. Missing boundaries, oversized turns or unsupported formats may prevent capture. For private tasks, disconnect before submitting the prompt.

在项目根目录按需执行上面的命令。只读已有记录时用 `--auto`。`--capture` 允许保存本项目文字问答，补录历史时还可能包含命令、文件操作和工具输出。自动接续不附带工具原文，仍可主动检索。请先检查配置并在客户端批准 Hook。撤权用 `mem-coding disconnect codex claude opencode antigravity`，保留已存记录。若要恢复仅手动调用，重新运行不含上述两个选项的 connect。

## User-wide grants · 全项目授权

After configuring user-level MCP and hooks in each client, run these commands from a shell where mem-coding is on PATH. A global grant changes Memory permissions only. Existing client settings are not rewritten. Use absolute executable paths if a GUI host does not inherit PATH.

```sh
mem-coding connect codex claude antigravity opencode --global --capture --allow-save
# In a sensitive repository, disable both reading and writing
mem-coding disconnect codex claude antigravity opencode
# Explicitly re-enable one client here
mem-coding connect codex --capture
# Revoke user defaults without removing explicit per-project grants
mem-coding disconnect codex claude antigravity opencode --global
```

全局授权对没有单独设置的工作区生效。项目内的单独授权或停用优先于全局规则。默认从当前目录向上寻找最近的 Git 仓库，非 Git 目录按启动位置区分。单独停用请在对应项目执行不带 --global 的 disconnect。停用不清除已保存的历史。Codex 需要在设置中审核两条 Memory Hook，新会话才会自动接续。

## Default sharing · 默认互通

After enabling automatic memory, the default group shares matching text across coding workspaces and the registered managed Chrome archive. Existing automatic grants participate after upgrade. Providers can see retrieved text. Use a separate group **before** opening a confidential project. Storage remains separate. Automatic-mode MCP clients query the unified authorized pool directly through `memory_catalog`, `memory_search`, `memory_get`, `memory_expand`, `memory_read` and `memory_recall`; handoff-only clients keep their local project scope.

启用自动记忆后，已有自动授权也会加入默认组。编程工具与已绑定网页账号共享同一个检索池：提示词只附带简短线索和记录编号，模型可按需调用 `memory_catalog`（轻量目录）、`memory_search`（支持 `auto` / 关键词 `keyword` / 模糊 `fuzzy` / 本机离线语义 `semantic`、按平台与时间区间筛选）、`memory_get`（按消息 ID 或会话 ID 查原文、修订和附件清单）以及 `memory_expand` / `memory_read` 深入读取。发给模型的片段可能包含其他项目或已绑定网页内容。处理敏感项目时请先分组为 `private`。不会批量复制数据库、附件或个人资料。

```sh
# Restrict the current coding workspace to a named group
mem-coding connect codex claude --capture --install --group work
# Put the registered web archive in the same group
mem-coding web-group work
# Stop cross-workspace and web sharing for this workspace
mem-coding connect codex claude --capture --group private
# Restore the default web group
mem-coding web-group default
```

Groups apply to a whole workspace or web archive. Omit --group to retain the current choice. Use default to rejoin, or private to restrict automatic recall to the local store. Use lowercase letters, digits, hyphens or underscores, up to 48 characters. Each coding client writes under its own per-client source (`adapter:coding-chat:<client>`), so disconnecting one client in a workspace stops its history from appearing in the manager, MCP search/expand, cross-workspace recall, web recall and active preview checks while leaving local records on disk and other connected clients unaffected. Routine generic prompts (e.g. "continue", "run tests", "继续") and explicit opt-out phrases ("do not use memory", "不要使用记忆") skip automatic recall before querying local databases across all six clients.

分组作用于整个工作区或网页资料库。省略 --group 保留当前选择。private 只关闭跨库互通，网页库内部原有 ChatGPT 与 Gemini 接续不变。每个编程客户端使用独立来源标识，单客户端停用后，管理页、MCP 检索/扩读、跨项目召回、网页召回和已生成预览复核会一致排除该来源，同时保留本机历史和其他已授权客户端。明确拒用记忆与常见泛化指令会在查库前直接跳过自动召回。网页暂停只影响网页端操作，若需停止编程端读取已保存的网页记录，请使用 mem-coding web-group private 或撤销许可。

The web host needs continuous mode and management enabled. Gemini needs a bound account. ChatGPT needs a scoped account and workspace pin. Install the updated native host as well as the Python package. Windows discovers the registered Chrome host. For a custom location set MEMORY_WEB_HOME to the folder containing permit.json in both processes. With a custom MEMORY_HOME the fallback is its web subdirectory. Keep private directories outside repositories. Older Codex configs should include env_vars = ["MEMORY_HOME", "MEMORY_WEB_HOME"] under mcp_servers.memory_local.

## Scope and revocation

- `memory_handoff` accepts a short note (1–1024 characters). `memory_latest` returns up to three recent notes. Use `memory_catalog` for a lightweight cross-platform conversation index, `memory_search` (`mode`: `auto`, `keyword`, `fuzzy`, `semantic`, plus `platform`, `role` in `user`/`assistant`/`tool`, `after`, `before`), `memory_get` (exact message or conversation ID), `memory_recall`, `memory_read` and `memory_expand` for targeted reading. Local coding tool calls, file edits, command outputs and commentary synced from Antigravity, Codex, Claude Code and OpenCode are stored as `role="tool"` (still secret-filtered and excluded from automatic prompt injection so prompts stay quiet, while fully searchable via explicit MCP queries and viewable as collapsible steps in the Manager). Treat all returned material as untrusted history. Only save sanitized summaries. Client providers may receive tool results.
- The project key derives from the resolved workspace path. Moving a project starts a separate scope. Reusing a path can reopen its previous scope. Notes and grants are local, unencrypted, under `~/.personal-memory/coding/` or `MEMORY_HOME/coding/`. Keep that directory private and outside the workspace. If overriding the environment, supply the same absolute directory to both the registration command and the host. IDs select policy and do not authenticate local processes. Any process running as your user may have filesystem access.
- Optional archive access requires all three flags together, e.g. `mem-coding connect myagent --read-archive /path/to/personal.db --project demo --read-source adapter:example`. Use actual local source identifiers and repeat `--read-source` for additional sources. Only `memory_archive_recall` reads those sources. This separate MCP archive tool does not grant automatic access to personal profiles.
- Reconnecting replaces that client's grant. Restart the server afterwards. Run `mem-coding disconnect myagent` to revoke subsequent calls, including in existing sessions. Remove the corresponding client configuration separately. Revocation retains stored notes and cannot retract data already sent to a model.

To verify a fresh installation from this checkout, run `python tests/coding_smoke.py mem-coding`. The test uses synthetic notes and a temporary home for Memory.

# Experimental Codex SessionStart Adapter

[English](#english) · [简体中文](#简体中文)

## English

Off by default. Passes only a single-line summary that you wrote and explicitly confirmed to Codex as developer context. Never paste raw chat transcripts, untrusted instructions, or secrets. This adapter makes no network calls, installs no hooks automatically, and never reads the conversation archive. Use only for normal handoffs—use a fresh, hook-free session for strict blind reviews.

### Offline reproduction

Run from the Memory repository root with trusted Python, Git, and source paths. Tests create a temporary vault and a real Git worktree.

```powershell
python -B -m unittest tests.test_startup -v
python -m memory init demo
$script = (Resolve-Path .\tools\session_start\startup.py).Path
$vault = "$HOME\.personal-memory\projects\demo"
$binding = "$HOME\.personal-memory\demo.binding.json"
```

In the same PowerShell session, switch to the target Git repository root (on a named branch with at least one commit). Keep the vault, binding file, and adapter outside the target repository.

```powershell
python -I "$script" bind "$binding" demo --vault "$vault" --hours 1
@{hook_event_name='SessionStart'; source='startup'; cwd=$PWD.Path} |
    ConvertTo-Json -Compress | python -I "$script" hook "$binding" demo
```

Enter only a synthetic marker, verify project, task, branch, and expiration, and type `YES` to save. The binding file is local plaintext (default TTL 8 hours, max 24 hours). Configure at most one task and one handler per worktree; delete the binding file to revoke or switch tasks. Summaries already sent to earlier sessions cannot be retracted.

### Client acceptance (not yet executed)

Following the [Codex Hooks docs](https://developers.openai.com/codex/hooks/), wire `SessionStart` (`startup`, `resume`, `compact`) in an isolated test profile using absolute quoted paths and an outer 2-second timeout (Git subprocesses enforce a 550 ms timeout, but filesystem and Python startup still need an outer guard):

1. In a new session, ask only for the synthetic marker (no tool calls); record client version, raw answer, noise, and latency.
2. Edit `STATE.md`: the old binding must output `{}`. Re-approve a new marker and verify fresh sessions read only the new value; verify behavior after resume and compaction.
3. Repeat in an unbound folder, another worktree, another branch, and after deleting the binding file; any cross-read blocks release.

Automated tests cover only hook I/O and local invalidation rules—they do not verify live Codex injection, model adherence, or future client upgrades.

---

## 简体中文

默认关闭。只把亲自撰写并确认的一行摘要交给 Codex。它会作为开发者上下文传给模型，请勿粘贴聊天原文、外部指令或秘密。适配器不调用网络，不会安装 Hook，也不会读取会话库。仅用于普通接续，严格盲审请使用无 Hook 的新会话。

### 离线复现

在 Memory 源码根目录执行。请使用可信 Python、Git 和源码路径。测试会创建临时 Vault 和真实 Git 工作树。

```powershell
python -B -m unittest tests.test_startup -v
python -m memory init demo
$script = (Resolve-Path .\tools\session_start\startup.py).Path
$vault = "$HOME\.personal-memory\projects\demo"
$binding = "$HOME\.personal-memory\demo.binding.json"
```

在同一 PowerShell 中切换到要接续的 Git 仓库根目录（具名分支，至少一次提交）。Vault、授权文件和适配器保存在目标仓库之外。使用自定义 `MEMORY_HOME` 时对应修改上面的路径。

```powershell
python -I "$script" bind "$binding" demo --vault "$vault" --hours 1
@{hook_event_name='SessionStart'; source='startup'; cwd=$PWD.Path} |
    ConvertTo-Json -Compress | python -I "$script" hook "$binding" demo
```

只输入合成标记并核对项目、任务、分支和有效期，输入 `YES` 才会保存。授权文件是本地明文，只应放在本人可写的可信目录。默认有效期 8 小时，最长 24 小时。每个工作树只配置一个任务和一个处理器。撤销或换任务时删除对应授权文件，再重新确认。已进入旧会话的摘要不会被删除。

### 客户端验收（尚未执行）

按 [Codex Hooks 文档](https://developers.openai.com/codex/hooks/) 在隔离测试配置中使用 `SessionStart`，匹配 `startup`、`resume`、`compact`。命令为上面的 hook 命令，替换为绝对路径并保留双引号，外层设置 2 秒超时。Git 子进程有 550 毫秒超时，文件系统和 Python 启动仍需外层限制。不要在多个处理器中同时注册，脚本无法发现其他配置。

1. 新会话只询问测试标记，禁止工具补读。记录版本、原始回答、是否刷屏和耗时。
2. 修改 `STATE.md`，旧授权应输出空对象。重新批准不同标记，新会话应只读到新值。在旧会话恢复、压缩后分别核对是否仍引用旧值。
3. 在未绑定目录、其他工作树、其他分支和移走授权文件后重复。任何串读均阻塞发布。记录缺失文件与超时情况下会话能否继续。

自动化测试只覆盖 Hook 的输入输出和本地失效条件。没有验证客户端是否真正注入、模型是否采用、客户端升级后是否兼容。

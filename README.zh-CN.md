# Memory

[隐私与数据流](PRIVACY.md) · [导入六个平台的历史对话](HISTORY.md)

[接入任意 stdio MCP 客户端，包括 Codex、Claude Code、Antigravity 和 OpenCode](CODING.md)。支持 Python 3.11 及以上，无需下载模型。可选[首答召回与文字会话采集](CODING.md#automatic-recall-and-optional-text-capture--自动接续)，并保留 ChatGPT 项目结构、Gemini Gem 以及各编程工具的工作区、分支、模型、思考摘要与工具记录。

当前版本 `0.5.0a18`（历史里程碑可参考 [0.5.0a13 交付检查](docs/DELIVERY-0.5.0a13.zh-CN.md)）。[此前的网页接续实验](tools/web_archive/README.md#continuous-mode)用专用登录配置验证过 ChatGPT 与 Gemini 双向首答。当前版本的本地模拟测试不能替代真实账号复验。

[初版发布复盘](RELEASE-REVIEW.zh-CN.md) · [项目纲领](CHARTER.zh-CN.md) · [架构与验收记录](ARCHITECTURE.zh-CN.md) · [本地客户端接入实验](BRIDGE.md)

[English](README.md) · `0.5.0a18` · Python 3.11+ · 本地存储 · [MIT License](LICENSE) · Alpha

Memory 让你在换 AI 后找回过去讨论的依据。可以把聊天记录保存在本地，提问时检索相关片段，再按引用回到原文。[实验接口](BRIDGE.md)支持按来源读取、可选的离线语义检索和前台跟踪 Codex 日志。

![Memory 管理页预览（合成示例数据）](docs/manager-preview.png)

### 一条命令离线试用

无需登录、不连外网、不读取你的真实聊天库，在临时目录中直接体验召回、后续更正、拒答无关问题和撤销生效：

```powershell
python -m memory demo --lang zh
```

### 在 Windows Chrome / Edge 上一次授权，跨会话使用

[Windows 双击安装指南](INSTALL-WINDOWS.zh-CN.md)提供桌面安装向导（同时支持 Chrome 和 Edge 原生宿主注册）和保留资料的卸载方式。可在自己的日常浏览器中加载扩展，首次需要手动授权站点和确认账号。下面的手动安装步骤与向导二选一。

安装后点击扩展图标，在「个人记忆」中查看自动整理的原话、手动添加和编辑偏好。在「对话记录」中统一查看网页与同组编程工具的已存问答、搜索定位原文、补充「记录更正」、一键「复制交接」或撤销单条本地消息。在「授权设置」中一键绑定或解绑 Gemini / ChatGPT、开关四个编程工具并自动同步本机编程历史，或一键导出含 ChatGPT 兼容 JSON、Markdown 与原件的 未加密 ZIP 迁移包。新版采集会尽量保存代码块、表格、数学公式、图片和附件。旧版纯文本记录仍可阅读。需要留存本地上传的图片和文件时，可在「授权设置」开启「在本机保存上传原件」。默认关闭，单次总计最多 1 MiB，详见 [Windows 使用说明](INSTALL-WINDOWS.zh-CN.md)。界面不通过网络服务开放管理接口。手动安装请为持续许可加上 `--manage`，旧许可不会自动获得读写权限。

请先用不含隐私的对话测试。新版桌面安装和新建的 `--manage` 许可都要求先绑定网站账号。ChatGPT 需要严格核验邮箱和工作区才能补录网页历史并与编程工具互通。自动授权默认跨项目分享相关文字，敏感项目请先[设置分组或关闭跨库互通](CODING.md#default-sharing--默认互通)。

1. 在 `chrome://extensions` 加载已解压的 [extension](tools/web_archive/extension) 目录，打开扩展选项，复制扩展 ID。
2. 从可信源码目录执行以下两条命令。替换扩展 ID，并选择一个全新的本地私有目录。第二条命令注册当前 Windows 用户的 Chrome 宿主。

```powershell
python -B -m tools.web_archive.prepare D:\MemoryLab\personal --extension YOUR_EXTENSION_ID --account home --project personal --continuous --manage --bind-gemini
python -B -m tools.web_archive.register D:\MemoryLab\personal
```

3. 提示时输入指定的 Gemini 邮箱。在扩展「授权设置」中核对 Gemini 账号，用严格锁连接 ChatGPT。按浏览器提示批准网站访问，已暂停时点「开启采集」。扩展会在问答稳定后尝试保存。输入停顿后会自动查找相关原文。严格锁会在打开页面时自动核验同源会话解锁，仅在无法自动核验或切换身份时需要重新展示邮箱和工作区。

绑定模式支持 `/app` 和 `/u/数字/app`，以网页上的账号标识为准，序号变化无需重新绑定。显示 **LOCK** 表示账号不匹配或无法确认。切回指定账号后若仍显示旧会话，请刷新页面。扩展不会替你切换 Google 账号。原有未绑定授权不会自动升级，请先更新。更换绑定时先暂停，在设置里解绑并重新核对，新账号不会自动继承旧账号的会话。

点击扩展图标可暂停两站。暂停不会清除已存记录，恢复后仍在页面上显示的对话可能被归档。换号前先暂停并关闭原页面。彻底停用时先暂停，再运行 `python -B -m tools.web_archive.register D:\MemoryLab\personal --remove` 并移除扩展。详见[授权范围及测试说明](tools/web_archive/README.md#continuous-mode)。

### 只允许指定页面

如需临时授权，仍可按[单页实验步骤](tools/web_archive/README.md#cross-platform-drafts)点击扩展归档来源对话。另一端有两种接续方式。

- **自动召回**。准备授权时加上 `--recall-to` 指定目标网址并启用 `--auto-recall`。在目标页按一次 **Alt+Shift+K**，看到 AUTO 后开始提问。停笔约 1.5 秒会自动检索。再次按键、刷新、地址改变或授权到期都会停止。
- **单次召回**。写好问题后按 **Alt+Shift+M**。

命中后，输入框保留你的原话。点击“随问题发送记忆”可展开完整内容，点击“取消”可只发问题。改字会撤下旧预览。按回车或点击支持的发送按钮时，扩展才把记忆交给网站编辑器，发送仍由网站处理。快速发送可能来不及召回。若发送失败，请检查草稿。单页模式下，离开首页进入具体会话后需单独授权新网址。

归档开启时，支持的用户消息会把记忆折叠在问题下方。**折叠仅影响本机显示**，网站、复制、导出或其他设备仍可能保留完整内容。

现在也可以手动交接目标、限制和下一步。项目快照是可编辑的 Markdown，基础命令不需要 API Key，程序不会自动发送消息。

## 在 Codex CLI 第一次提问时带上历史依据

从可信的项目源码目录运行，输入一行问题。把目录和来源换成自己已导入的归档。默认只在本地预览，去掉 `--read-source profile:personal` 就不会带上个人资料。

```powershell
python -B -m tools.prompt_recall.codex --home D:\MemoryData --read-source chatgpt:demo --read-source profile:personal --follow-up
```

加 `--run` 会重新检索，并将问题和命中的片段发给当前 Codex CLI 配置的模型服务，启动一次只读任务。历史原文可能出现在终端输出中。这是单次入口，普通 Codex 会话不受影响。[联测及语义检索说明](tools/prompt_recall/README.md#codex-cli)

## 让不同客户端记住常用信息

适合单独保存反复用到、由你确认过的偏好或事实。例如只在聊终端和安装时说明操作系统，临时设备用七天后自动停止提供。以下命令使用独立的演示目录。

```powershell
$demo = Join-Path $env:TEMP ("memory-demo-" + [guid]::NewGuid())
python -m memory --home $demo profile set 回复偏好 "先给结论，必要时再展开" --always
python -m memory --home $demo profile set 开发环境 "Windows，使用 PowerShell" --when 终端 --when 安装 --days 7
python -m memory --home $demo profile list
'{"schema":"memory.client/1","op":"before_prompt","prompt":"终端怎么切换目录？"}' | python -m memory --home $demo bridge personal --binding demo --read-source profile:personal
python -m memory --home $demo profile forget 开发环境
```

同名 `set` 会替换内容、条件和期限。默认存入 `personal`，可用 `profile --project school set ...` 分开管理。用 `-` 代替正文可从标准输入读取一行。资料是本机明文，勿存密码、令牌等秘密。过期只停止召回，`forget` 删除本地条目，无法撤回已经发给其他平台的副本。

保存不等于授权共享。客户端必须显式获准读取 `profile:集合名`，即使已能读取聊天记录也是如此。每次最多选三条，关键词命中优先，当前问题优先于旧偏好。严格盲审和指定原文不附带资料。见[如何生成临时读取许可](tools/prompt_recall/README.md#prepare-a-read-permit)。

在安装向导勾选自动维护，或手动准备绑定的持续许可时加 `--auto-profile`，可从首次采集的用户消息中整理称呼、操作系统、编程语言、回复语言和风格。只匹配明确的单句，例如“我常用 Windows 11”“我偏好用中文回复”。用“更正，我常用 macOS”替换自动条目。手动编辑优先。模型回答不会自动写入资料。撤销原消息会同步移除仍由该消息生成的条目。删除条目不会删除原对话，原话仍可能通过历史检索出现。

桌面向导在首次安装时默认关闭自动整理、偏好共享和编程工具接入，由你按需开启；原地升级会保留既有授权。手动准备持续许可时，个人资料默认不共享。加 `--profile-to gemini --bind-gemini` 可授权绑定的 Gemini 账号，另加 `--profile-to chatgpt` 可授权 ChatGPT。请用 `--manage` 并在管理页严格核验 ChatGPT 邮箱和当前工作区。资料须保存在许可对应的目录和项目中。即使没有找到相关对话，命中的偏好也能单独预览。附带内容可能留在平台记录里，折叠只改变本机显示。详见[网页授权说明](tools/web_archive/README.md#optional-project-profile)。

预览最多保留 60 秒，切换标签页会撤下。本地会定期检查选中的个人资料和历史引文。资料过期、条目修改或撤销、来源会话追加新一轮对话时，会取消整份预览，保留问题原文。检查只覆盖已写入本地库的变化，且有短暂延迟。刚改完资料请等旧预览消失或手动取消，再发送。需要重新召回时可编辑问题或按 **Alt+Shift+M**。

## 用两条命令试一次

在源码目录用 Python 3.11 或更新版本运行，无需安装。

```powershell
python -m memory note demo --goal "整理六月简报" --constraint "控制在 500 字以内" --next "核对采访引文"
python -m memory handoff demo --dest Claude --preview
```

将 `--preview` 换成 `--copy`，核对内容并输入 y，然后在目标聊天窗口粘贴。需要英文标题时加 `--lang en`。预览会显示在终端，不登记为已批准。

在虚拟环境中执行 `python -m pip install .` 可以用 `mem` 代替 `python -m memory`。历史检索需要 SQLite FTS5。

## 维护任务

```powershell
python -m memory projects
python -m memory show demo
python -m memory note demo --observed "已核对两处引文" --question "配图是否获授权？"
python -m memory note demo --idea "缩短开场段落"
python -m memory done demo STEP_ID
```

用 show 显示的下一步 ID 替换 STEP_ID，确认后移除这条待办。note 直接保存本人输入，同一字段可以重复，完全相同的条目只记一次。修改已有目标需要同时传入 `--goal` 和 `--replace-goal`。命令行可能保留历史，敏感内容不要写入参数。

最新几行还没整理好时，复制选区，执行 `python -m memory handoff demo --dest Gemini --with-clip --copy`。选区仅进入这一次普通纯文本交接，带有未核实标记。确认后剪贴板会被完整交接文本覆盖。选区会出现在终端和输出中，不写入项目笔记。

直接编辑 STATE.md 和 DECISIONS.md 时保留标题，每条使用单独一行 `- [唯一ID] 正文`。已确认决定只放在 DECISIONS.md 的 accepted 段。

## 独立评审

用 show 找到目标和各项约束的 ID，逐条执行 qualify。可按需批准观测和问题。建议在新聊天中粘贴。

```powershell
python -m memory qualify demo ITEM_ID
python -m memory handoff demo --mode strict_blind --dest Gemini --copy
```

确认时输入 y。严格盲审仅包含已批准的目标、约束、观测和问题。必须先批准全部目标与约束。改动条目内容后需重新批准。风险词提示无法排除语义暗示，请核对最终文本。--dest 是预览标签，不会验证实际粘贴位置。复制可能进入系统剪贴板历史，剪贴板功能需要 Tk，主要面向 Windows。无桌面时可改用 --out 新文件名。

## 将进展带回来

选中最新的几行纯文本或 checkpoint JSON，复制后运行下列命令。纯文本按行成为观测，所有变更先展示差异。不会自动批准结论。

```powershell
python -m memory ingest-clip demo
python -m memory ingest-clip demo --apply
```

结构化示例使用 UTF-8 文件。以下命令用 Python 串联 stdin/stdout，避免 PowerShell 旧版编码转换。请在仓库根目录运行，仅使用虚构 demo 数据。

```powershell
mkdir local -Force
python -m memory handoff demo --dest custom --json --out local/packet.json
python -c "import subprocess,sys,pathlib; p=pathlib.Path('local'); (p/'reply.json').write_bytes(subprocess.check_output([sys.executable,'examples/custom_demo_agent.py'],input=(p/'packet.json').read_bytes()))"
python -m memory checkpoint demo local/reply.json --apply
```

仅普通全量交接可用于此示例。过期版本会被拒绝。已存在的交接文件不会被覆盖。协议见 [handoff](schemas/handoff.schema.json) 和 [checkpoint](schemas/checkpoint.schema.json)。

## 查询个人归档

```powershell
python -m memory import personal "C:\Exports\conversations.json"
python -m memory search "简报" --project personal --text
python -m memory search "src/main.rs"
python -m memory search --after 2026-12-14T00:00:00+08:00 --before 2026-12-17T00:00:00+08:00
python -m memory expand MESSAGE_ID --radius 3 --text
python -m memory revoke MESSAGE_ID
python -m memory export backup.zip
python -m memory sync folder "D:\OneDrive\MemorySync"
```

支持 ChatGPT 官方 JSON、ZIP（匹配的 JSON 解压后合计不超过 256 MiB）和单个 Codex JSONL。`export` 可将个人记忆、对话记录（同时含 ChatGPT 兼容结构与平铺修订记录）、撤销清单（`tombstones.json`）、可读 Markdown 和本机原件导出为便携 ZIP；`sync export / import / folder` 支持多设备间通过 ZIP 包或共享文件夹（OneDrive / Syncthing / U 盘 / 局域网）无损合并与双向同步。只索引可支持的文字。时间区间左闭右开。重新导入会重读文件，先导入旧快照再导入新快照，最后一次决定活动分支。仅保留最新正文和修订计数。撤销按稳定 ID 生效，不清除原始文件、其他副本或旧备份。已登记交接包的精确匹配可从默认检索排除，改写后的副本可能被召回。

## 数据与测试

默认个人数据在 ~/.personal-memory，明文存储。用环境变量 MEMORY_HOME 或全局参数 --home 指定其他目录，放在代码仓库外。只支持单个个人信任域。项目过滤不是访问控制。备份前退出所有写入进程，复制整个目录并保留撤销记录。不要公开发布真实归档、交接包或测试日志。

```powershell
python -m unittest discover -v
python -m tests.disk_benchmark
```

磁盘测试用临时合成数据，保留操作系统缓存。真实平台端到端耗时与长期使用效果仍待验证。

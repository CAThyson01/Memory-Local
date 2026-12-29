# Privacy and Data Flow

[English](#english) · [简体中文](#简体中文)

## English

**Use Memory on a device and OS account you control.** The archive, settings and exports are local plaintext. Someone who can read those files can read your history. Separate sharing groups limit what Memory retrieves. They do not provide encryption or protect against another program running as you.

### What happens when you use it

| Action | Data and destination |
| --- | --- |
| Run `mem demo` | Creates a temporary SQLite archive with invented messages, runs two lookups and a revocation, then removes the sample directory. No sign-in, connection to a provider or model download. |
| Connect a web account | The extension requests access to ChatGPT and Gemini pages. It checks visible account and workspace information and, where supported, site session metadata. Account identifiers are matched locally. The strict ChatGPT connection can use your signed-in site to fetch supported history. A profile lock gives less assurance than a verified workspace. |
| Enable capture or import history | Supported text, times, titles, project names, workspace paths, branches, model names, visible step summaries and selected tool activity can be saved locally. Edits may leave earlier revisions. Secret filters can miss sensitive text. Web upload originals require a separate setting. Export files you import may themselves contain original attachments. |
| Ask a question | A draft can be passed to the local app for retrieval. A supported send or a coding hook may include an excerpt, correction or enabled preference in the request to the destination AI. A folded preview can still be part of the provider's saved conversation. An authorized MCP client can ask for more text, including tool records. |
| Enable a coding tool | User-wide capture applies across projects unless overridden. Local history may be imported automatically. Authorized sources in the same group can share relevant information across clients, including web and coding clients. A project name alone does not isolate it. |
| Copy or export | A reviewed handoff goes to the OS clipboard. A ZIP or sync folder can contain text, revisions, preference data, attachments and deletion markers. Other clipboard or file sync software can transfer these copies off the device. |
| Check for updates | The Windows **Check GitHub Releases** action contacts GitHub only when you click it. The Git repository contains source code and docs only; optional prebuilt Windows packages and `.sha256` checksums are published separately under GitHub Releases (with MIT-licensed local ONNX models included only in `Local-ONNX`). |

### Stay in control

- **Before connecting** a confidential project, use a separate OS account or leave it disconnected. For a connected workspace, **Isolate** limits cross-project access. **Pause** stops automatic use for the project. Web capture and coding permissions have separate controls.
- **Before sending**, choose **Skip** to omit a preview, or enable private mode for the conversation. Skipping a preview does not disable capture. Use harmless test data first. Do not paste credentials.
- **After saving**, inspect the source in **Conversations**. Revoke the local message to remove it from active retrieval. Forgetting a preference leaves the original conversation searchable. Revoke or delete other copies separately. Already sent messages, provider exports, other devices and old backups cannot be withdrawn by a local deletion.
- **When leaving**, disconnect clients, remove the browser extension and uninstall. Uninstall preserves your data. The CLI defaults to `~/.personal-memory`, coding archives to its `coding` subdirectory and Windows web data to `%LOCALAPPDATA%\MemoryDesktop\data`. Custom paths may differ. Review backups and close writers before removing files. Keep archives and sync folders outside Git.

## 简体中文

**请在自己控制的设备和系统账号下使用。** 资料库、设置和导出文件以明文保存。有权读取这些文件的程序或用户也能看到内容。分组只能限制 Memory 的检索范围，无法加密文件或隔离同一系统账号下的其他程序。

### 数据去了哪里

| 操作 | 影响 |
| --- | --- |
| 运行 `mem demo --lang zh` | 在临时目录用虚构对话进行检索、更正和撤销演示，结束时清理。不登录、不联系 AI 平台、不下载模型。 |
| 连接网页账号 | 扩展申请访问 ChatGPT 和 Gemini 页面，在本机核对可见账号、工作区和网站可提供的登录信息。ChatGPT 严格绑定后可通过当前登录的网站获取支持的历史。轻量绑定只能核对部分资料。 |
| 开启采集或导入旧记录 | 本机可能保存对话、编辑前版本、日期、项目名、路径、分支、模型名、可见步骤摘要及部分工具操作。敏感内容过滤可能漏检。保存网页上传原件需要另行开启，导入的压缩包本身也可能包含原件。 |
| 提问 | 草稿会在本机查找相关内容。发送时，接收问题的 AI 服务可能一并收到原文片段、更正或已授权的偏好。页面上折叠的内容仍可能被对方保存。已授权的 MCP 客户端还可以按需查阅更多原文和工具记录。 |
| 连接编程工具 | 全局采集会覆盖没有单独设置的项目，也可能自动导入历史。同组且已授权的工具和网页默认互通。给项目取名不会自动隔离。 |
| 复制和导出 | 核对后的交接文字会进入系统剪贴板。迁移包或同步目录可能含原文、修订记录、偏好、附件和撤销标记。剪贴板或云盘同步可能把它们带到其他设备。 |
| 在线检查更新 | Windows 里的“在线检查 GitHub 新版”仅在你手动点击时访问 GitHub。代码仓库本身只包含源码与文档；可选的 Windows 预编译安装包与 `.sha256` 校验文件另行发布在 GitHub Releases（仅全量 `Local-ONNX` 包附带 MIT 协议的本地 ONNX 模型）。 |

### 如何退出或减少共享

- 涉密项目建议不接入或改用独立的系统账号。已接入的项目可选“隔离”来限制跨项目互通，选“暂停”来停用该项目的自动处理。网页采集和编程授权分别控制。
- 发送前可以选“本次不用”跳过预览，或先开启本次会话的私聊。跳过预览不会关闭采集。先用无敏感内容的样例试用，别粘贴凭据。
- 在“对话记录”核对来源，撤销消息会让它退出本机检索。忘记偏好后，原对话仍可搜索。本机撤销无法收回已发送的文字、第三方导出、其他设备或旧备份中的副本。
- 不再使用时，先断开工具、移除浏览器扩展，再卸载。卸载会保留资料。命令行默认使用 `~/.personal-memory`，编程资料在其 `coding` 子目录，Windows 网页资料在 `%LOCALAPPDATA%\MemoryDesktop\data`。自选路径可能不同。清理前先核对备份并关闭写入程序，资料库和同步目录请放在代码仓库之外。

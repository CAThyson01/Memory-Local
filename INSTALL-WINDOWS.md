# Memory Windows Setup Guide

[简体中文](INSTALL-WINDOWS.zh-CN.md)

Use a single Chrome or Edge profile on your own Windows desktop. You can use your everyday profile. Avoid loading the same extension into other profiles on the same Windows account. The local app is shared. No administrator privileges are required.

## Install & First Connection

1. Extract the full bundle. Keep `_internal` next to `Memory.exe`. Double-click `Memory.exe` in the extracted folder.
   - To install from source, use Python 3.11+ with Tk and double-click `Install-Memory.cmd` in the repository root. Keep Python installed.
2. Choose the install folder (default `%LOCALAPPDATA%\MemoryDesktop`). You can enter your Gemini email now to limit capture to that account. On a new installation coding tools and personal preference sharing start off by default so you opt in explicitly. Select **Recall only** or **Save & sync** for any tool you want to connect (existing permissions are preserved on upgrades, and explicit project settings have priority).
3. Choose **Install & Auto-Configure**. Setup creates the local archive and registers the current user's Chrome and Edge host. Check the completion screen for skipped items. Restart connected coding tools and approve hooks in the client when required. Click **Copy Path**.
4. Open `chrome://extensions` or `edge://extensions`, enable **Developer mode**, choose **Load unpacked** and paste the installed path. Follow your organization's browser policy. The installer cannot grant site access for you.
5. Click the extension icon and open **Settings**. On a new install each site waits for a binding.
   - For Gemini, choose **Connect Gemini** or **Verify account** if you supplied the email. If asked to confirm, check the email before connecting. Cancel if it is wrong and open the correct account in the same window.
   - For ChatGPT, choose **Connect ChatGPT (Strict)**. Expand the sidebar, open the profile menu, hover over your name and check the email and active workspace. Once bound, ChatGPT auto-verifies matching same-origin sessions on reload and only asks for the menu check as a fallback when identity is unclear. **Light lock** only compares visible profile details. It cannot unlock automatic history sync or coding integration.
   - If paused, click **Enable capture**. Start with a harmless test phrase. Check **Conversations** for the saved response, then ask about the topic in a new chat on the other site. Expand the preview to inspect the excerpt before sending. Quick sends can miss recall.
   - ChatGPT background history sync needs a verified strict lock and active capture. A partial result means more history may remain. The manager can also detect supported ChatGPT and Gemini Takeout exports in Downloads. Check the source account before importing or assigning legacy chats.

## Managing Memories, Corrections & Exports

- **Memories**: add, edit, or forget personal preferences with optional trigger keywords and expiration days. Automatic profile updates recognize clear first-person statements (e.g. "I use Windows 11", "I prefer concise answers") and natural updates; manual edits always take precedence.
- **Conversations**: browse and search web and authorized coding conversations in one timeline sorted by real chat dates. From any conversation you can **Record a correction** (appends a confirmed update while preserving original messages), **Copy handoff** to clipboard, save any turn as a personal memory, download saved originals, or **Revoke** individual turns.
- **Device transfer** uses unencrypted ZIP files that can contain chats, preferences, tool output and attachments. Update both devices first. Use a private folder on your own devices. Each **Two-way sync** click runs once. Unmatched accounts, groups or grants can leave records skipped or withdrawals pending. Retry with the original permissions. Old exports cannot be erased remotely. This is a selective transfer. For a full backup, stop writers and copy both data folders listed below.
- **Desktop Shortcut & Control Center**: setup creates a **Memory** Desktop shortcut by default (cleaned up automatically on uninstall). Opening it launches the Memory Desktop Control Center (with built-in Chinese / English language switching) to open the browser manager, check for or install in-place updates, sync local coding history, export/import device bundles, run two-way folder sync, or open your data folder.

## Offline Semantic Recall

The standard bundle uses keyword and fuzzy search with no model download. A separate build with trusted local ONNX models also supports semantic search and reranking. Recall without shared keywords is not guaranteed.

## Privacy & Isolation

- Local storage is plaintext. Web records live in `data` inside the selected installation folder. Coding archives default to `%USERPROFILE%\.personal-memory\coding`. Keep credentials and sensitive projects out of the archive.
- Bound web sites and enabled coding tools share one unified local search pool by default. Isolate any sensitive project directly in **Settings → Coding tools** (click **Isolate** on that project), or via CLI with `mem-coding project-group private` / `mem-coding web-group private`.
- Skip a preview for the current draft or mark a thread private before sharing sensitive information. On supported sends, the site receives the question and included context. Folding the excerpt in this browser does not remove it from the provider, exports or other devices. Disconnecting stops future use of that binding and keeps its records locally.

## Upgrade & Uninstall

- **In-place Update (no reinstall)**: Open **Memory Control Center** and choose **Check & Install Updates** (check GitHub Releases online or pick a local `.exe` updater), or double-click a newer `Memory-Update-*-ONNX.exe` / `Memory-Setup-*.exe`. When an existing installation is detected, setup opens directly in **One-click Update Mode**: it stops old background processes, updates app files, migrates schema metadata, and preserves your databases, account links, coding permissions, and existing local ONNX models automatically. Afterwards, click **Reload** once on Memory in `chrome://extensions`.
- **Relocate**: In Update Mode, choose **Change Folder / Options…** to move to a new folder, then load the new extension path and remove the old entry.
- **Uninstall**: Uninstall **Memory** from Windows Settings → Installed Apps (or run `Uninstall-Memory.cmd`) and remove the extension. Local databases are retained. You can disconnect coding tools too. Keeping those connections also keeps the runtime they need.

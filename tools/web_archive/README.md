# Web archive lab

### Build the Windows preview

From the repository root on Windows with Python 3.11+, Tk and PyInstaller available, build a local-only lexical version without model dependencies. Use a fresh output directory. The desktop smoke test launches the packaged native host with temporary synthetic data and requires no registration.

```powershell
python -B -m tools.web_archive.build_windows --dist dist/desktop
python -B -m tools.web_archive.desktop_smoke dist/desktop/Memory
Compress-Archive -Path dist/desktop/Memory -DestinationPath dist/Memory-Windows-preview.zip
```

To build the semantic variant, pass `--models local/edge` to `build_windows` in a Python environment with numpy, onnxruntime and tokenizers. Inspect that directory first. Include only the trusted embedding/encoder.onnx and relevance/reranker.onnx and their respective tokenizer.json files. Keep this build local. The same desktop smoke command also checks 45-day-old synthetic evidence, subject changes, delayed corrections and consecutive drafts on one native connection.

Continuous recall shares one serialized native connection across tabs. Each request checks its own permit and destination identity. A query times out after 15 seconds. Pause or 90 idle seconds releases the host. Strict ChatGPT locking is opt-in. A visible sidebar profile button must control the menu containing the account trigger, which in turn must control a visible submenu with one email and one aria-current workspace. A new document requires the user to reveal this menu again. The native host accepts a scoped digest and rejects the old profile proof after upgrading. Workspace names are display signals and are not stable IDs. No menu text is sent to the native host.

The web index uses cosine 0.50, relevance -4.3 and residual relevance -2.5 when there is enough question text left after removing shared Chinese phrases.

Light lock checks the visible sidebar label and avatar. The strict lock also checks the account and selected workspace. Both rely on the page rendering accurate, distinguishable controls. Only a verified strict lock enables automatic ChatGPT history sync and coding integration.

Run `python -B -m tests.large_recall_smoke` with the local ONNX pair available to check both ends of a 10,000-chat fixture. Web queries use a 0.75-second encoding budget checked between batches. Database scans, model loading, the first batch and reranking can take additional time. Continuous foreground pages issue up to 52 short warm requests (0.65-second encoding budget each) with no draft text. The host rechecks the permit and scoped proof, shares models and keeps separate in-memory vector caches for the two sources. An unchanged, focused draft can retry one miss at the end of warming. Above 32,768 chunks, the index keeps 8,192 at each end of the scan and a deterministic sample from the middle. Partial results are still subject to the normal relevance checks.

For installed-extension verification use `python -B -m tools.web_archive.continuous_smoke --bound --bundle dist/desktop/Memory --chrome PATH_TO_CHROME_FOR_TESTING_EXE`. This uses a disposable browser profile and a unique temporary host registration.

The toolbar action archives rendered text from an activated ChatGPT or Gemini tab. A separate grant lets the other platform preview evidence separately from the draft, either once or automatically while typing. Existing permits never enable automatic recall. No cookies permission, external message interface or HTTP listener is required.

## Continuous mode

The [Windows wizard](../../INSTALL-WINDOWS.zh-CN.md) prepares a dedicated installation. For manual setup, `--manage` grants the extension local management access to this project's profile and the two permitted web sources. This grant is independent of sharing. `--auto-profile` requires continuous mode with a Gemini binding. It processes only newly archived user turns using a small set of single-sentence rules. An explicit correction may replace an automatic value but never overwrites a manual edit. Neither option is added to old permits.

The manager groups the permitted web sources by conversation and shows local import time. Search keeps the surrounding turns and jumps to the first matching message. Long turns are reassembled across native replies. Only locally captured, visible messages can appear.

The optional `web_rich` table stores a restricted display tree per message, separate from text retrieval and model input. Revoking the message removes its tree. The viewer reconstructs allowed elements locally, including code, tables and MathML. TeX-only formulas can fall back to source. When a readable image cannot fit inline, the observer tries up to three WebP previews with a maximum edge of 1024 pixels, sharing the budget across images. Inline UTF-8 text and CSV data URLs can be percent encoded or base64 encoded. Only small embedded PDF, text and CSV files can be downloaded locally. The viewer never fetches remote media. Unreadable media or payloads beyond the 450 KiB per-message rich limit or 2 MiB snapshot budget may fall back to labels or text. These local copies are plaintext.

The separate **save upload originals** option is off by default. It requires continuous capture, local management and, on Gemini, a matching bound account. Only trusted upload selections with a matching send, question and media are eligible. The page drops pending file references on timeout, pause, account switch or unrelated navigation. No remote download URLs, extra browser permissions or clipboard access are used. Native messages still have the 2 MiB envelope limit. Up to eight supported originals totalling 1 MiB per send can be stored. The database deduplicates original bytes by SHA-256 under a 100 MiB quota, separate from rich previews. Each read checks project, source and message scope again. Revoking the final reference removes the blob. Originals include metadata and are not encrypted. They are excluded from retrieval, though text quoted by a model remains part of the conversation.

For a specific Gemini account, add `--bind-gemini` to the continuous preparation command below. Enter the email at the hidden prompt. The permit contains a SHA-256 digest of the normalized address. Treat this value as private because candidate addresses can be checked against it. It is a local matching aid, not an authentication credential. The extension does not choose or sign in to a Google account.

Bound mode supports both `/app` and `/u/N/app` and their conversation paths. The slot number can change. The extension checks the current Google account control, and when the header link is hidden on a conversation it also requires a matching sidebar account label. Missing or conflicting identity stops collection and recall and removes staged evidence. LOCK indicates that access was withheld. If stale messages remain after switching back, reload the conversation. The host separates bound Gemini history from legacy and differently bound sources. Unregister the old host and use a new folder for a new account pairing.

The check depends on site markup. It cannot authenticate a workspace or protect against a compromised page. ChatGPT still uses the local alias. Do not mix accounts in a profile. For the installed extension test below, use `--bound` to test mismatches, missing labels, sidebar conflicts, account changes and restart using fake accounts.

For testing, use one Windows Chrome profile with synthetic conversations. A personal installation may use one everyday profile. Never load the same extension in another profile under the same Windows user. The native registration is per Windows user. New managed permits require a binding per site. Older and unmanaged lab permits may allow unverified capture. Upgrade before using your own account.

1. In developer mode load the unpacked [extension](extension). Open its options to copy the ID.
2. In a trusted checkout, prepare a fresh private folder with a simple ASCII path. Keep this checkout, interpreter and data folder in place. Append `--models local/edge` to the first command only if the trusted model pair and isolated Python dependencies are available.

```powershell
python -B -m tools.web_archive.prepare D:\MemoryLab\personal --extension YOUR_EXTENSION_ID --account home --project personal --continuous --manage
python -B -m tools.web_archive.register D:\MemoryLab\personal
```

3. Open **Settings** and connect the intended accounts. Check the email and, for ChatGPT, the active workspace in the confirmation dialog. Grant the requested site access. If paused, select **Enable capture**. After a reload, reveal the ChatGPT profile submenu to recheck a strict lock. A typing pause starts a local lookup. On a supported send gesture, the site editor receives both the question and any attached evidence. Expired exact-page grants do not confer continuous access.
4. Click the extension icon and choose **Pause** to pause both sites. While paused, no new automatic queries or snapshots should start. Existing drafts, in-flight saves and local records are not withdrawn. Resume can capture the entire visible transcript, including messages from the pause. Close sensitive tabs before resuming. To stop permanently, pause, unregister with `python -B -m tools.web_archive.register D:\MemoryLab\personal --remove` and remove the extension. Removing the permit also prevents further host access. None of these actions deletes the database.

Registration uses the current user's Chrome NativeMessagingHosts key and refuses to replace an unrelated host. The continuous permit has no short session timeout. Chrome still checks the extension ID and the host checks the exact supported route and current permit on each operation. Keep regular and continuous setups separate.

### Optional project profile

Manual permits share no profile by default. Add `--profile-to gemini --bind-gemini` to let the bound Gemini account receive matching entries and `--profile-to chatgpt` to include ChatGPT. Use the strict lock for ChatGPT. Review the selected sites in Settings. Exact-page permits do not support profile sharing.

Use the same data folder and project as the permit. For example, after preparing the personal folder above, run the following commands to create and inspect a preference.

~~~powershell
python -m memory --home D:\MemoryLab\personal profile --project personal set style "Prefer short tables" --when compare
python -m memory --home D:\MemoryLab\personal profile --project personal list
~~~

The local host can suggest up to three matching entries even without a conversation match. Explicit conversation references omit the profile. A numbered Gemini link resolves by conversation ID within the permitted source. Its slot number grants no account access.

Use the same profile command with **forget style** to stop future retrieval. Attached information is sent to the site with the question and may remain in site history. Folding changes the display only. Normal local web capture strips the attachment from the user turn, but answers may repeat it.

Every preview expires within 60 seconds, sooner if the permit or a selected preference expires. Switching tabs clears the preview. Edit the question or use **Alt+Shift+M** to request a fresh one.

For web cross-chat updates, the extension reuses the trusted send and echo check independently of file saving. Only an explicit correction that matches the final user turn can acquire a local observation timestamp on first capture. Replaying a snapshot preserves the original timestamp, including unknown times. The lookup requires the same project and source, a later insertion than the matched statement or its local correction, and a repeated subject at the start of the statement. The packet includes the correction's conversation ID separately. A missing send event, a page reload before capture or ambiguous phrasing can prevent linking.

While a preview is staged, a temporary native monitor checks the permit, selected profile revisions, quoted message revisions and latest visible turns of both quoted conversations when applicable in local SQLite every 750 ms. It reads metadata without rerunning retrieval or loading a model. Revoking a quote, editing it or appending a turn to the source conversation withdraws the whole attachment. This includes new turns that might be corrections. Ordinary unrelated messages do not invalidate it. A change to the latest live correction in the same source scope conservatively withdraws the preview even if the subject differs. A disconnect or missing response for 2.5 seconds also cancels the attachment.

Checks are asynchronous and cover only changes already in the local archive. If you just changed or revoked a record, wait for the panel to disappear or cancel it before sending. A change on the remote site alone may never reach the local archive.

### Installed extension test

On Windows, `python -B -m tools.web_archive.continuous_smoke --chrome PATH_TO_CHROME_FOR_TESTING_EXE` uses a disposable profile, a temporary uniquely named current-user host registration and a copy of the extension. The copy pregrants the two test origins so no permission dialog is needed. The test exercises actual extension messaging, capture, retrieval, restart, pause and resume on offline fixtures. It removes the test registration in a finally block. Add `--public` to also load each real guest homepage in a visible window, switch offline and test staging synthetic evidence. Keep that window focused. No chat is submitted. The permission prompt and signed-in transcript selectors still require manual validation.

## Reproduce without any accounts

From the repository root, run the following commands. The first requires Python 3.11+ and the second uses Node 20+. The third additionally requires Python Playwright and desktop Chrome. It opens an isolated offline context with synthetic HTML, intercepts the test URLs locally and uses a **stub** for the extension port. The observer, native Python process, SQLite database and independent read client are real. No extension installation or registry changes are necessary.

```powershell
python -B -m unittest tests.test_web_archive
node tools/web_archive/worker.test.js
python -B -m tools.web_archive.smoke
python -B -m tools.web_archive.composer_smoke
python -B -m tools.web_archive.smoke --models local/edge
```

The smoke test runs both directions with matching conversation IDs. Chrome renders synthetic pages, the observer captures them and the worker passes a new question through a separate Python process to the destination editor. Chrome extension APIs and native messaging transport are simulated. The default run also checks the Gemini CLI BeforeAgent payload. The last command requires the trusted local ONNX pair and dependencies. It uses the clock paraphrase with no shared search terms. No hosted model or signed-in client runs.

## Windows lab setup for an isolated test profile

Use synthetic conversations only. Browser identity is unverified. An alias is a local label, and a person with local file access can change the permit. Do not enable this on a profile containing private work. Chrome native messaging registration is a separate manual integration step. The signed-in checks used a separate test registration and synthetic messages.

1. Load the unpacked [extension](extension) in a dedicated test profile. Copy its extension ID.
2. In a trusted checkout generate files in a **new private directory outside the repository**. Use the actual test conversation URL without query or fragment. The default expiry is 15 minutes. The Windows wrapper requires ASCII paths without percent signs.

```powershell
python -B -m tools.web_archive.prepare D:\MemoryLab\run1 --extension YOUR_EXTENSION_ID --account lab --project demo --url https://chatgpt.com/c/demo --url https://gemini.google.com/app/demo
```

3. Inspect the generated manifest, wrapper and permit. Follow [Chrome's native messaging registration guide](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging) for the per-user host named `org.memory.archive` if running a manual experiment. The manifest allows only this extension ID. The generator never registers or replaces a host.
4. Click the toolbar action in each authorized tab. Use up to 32 distinct exact URLs with repeated `--url` flags for one account alias and project. Each port is pinned to the URL approved at connection time. Click again to disconnect. A URL change, reload, port failure or expiry stops observation. Changing or removing the permit invalidates every existing connection on its next write. It does not delete existing records. Remove the lab host registration and test extension when finished.
5. Read the synthetic results locally. For Gemini use `web:gemini:lab` instead of `web:chatgpt:lab`. Both exact URLs and titles work as references. Do not grant a destination access to the whole database just to inspect a single source.

```powershell
'{"schema":"memory.client/1","op":"read","reference":"https://chatgpt.com/c/demo"}' |
  python -B -m memory --home D:\MemoryLab\run1 bridge demo --binding verifier --read-source web:chatgpt:lab
```

| Badge | Meaning |
| --- | --- |
| ON | Local host accepted the URL. No save confirmed yet |
| WAIT | No complete supported text pair, unknown markup, or generation in progress |
| … | Waiting for a host reply |
| OK | Last observed snapshot accepted. No claim about remote completeness |
| SKIP | Some messages remained revoked |
| NO | Unsupported URL or private window |
| BASE | No active export text for this project, alias and conversation |
| OLD | Snapshot ends before known history |
| DIFF | Message identity, content or branch mismatch |
| ERR | Disconnected or rejected. Check registration, permit, limits and changed history |

## Cross-platform drafts

For the isolated Windows lab above, replace the preparation command in step 2 with the following, using your synthetic source URLs. Continue with registration in step 3.

```powershell
python -B -m tools.web_archive.prepare D:\MemoryLab\run2 --extension YOUR_EXTENSION_ID --account lab --project demo --url https://chatgpt.com/c/demo --url https://gemini.google.com/app/demo --recall-to https://gemini.google.com/app --recall-to https://chatgpt.com/
```

Each `--recall-to` permits one exact destination, either a homepage shown above or a supported conversation URL. Omit the ChatGPT destination for one-way ChatGPT → Gemini use. The destination receives matches from the **entire opposite web source** under that project and account alias. The `--url` list controls capture only. Profiles, imported exports, other aliases and same-platform sources are excluded. Use a fresh lab for each account pairing.

1. Activate capture on the source conversation and wait for OK.
2. On the authorized destination, type your question and press **Alt+Shift+M** once. Check `chrome://extensions/shortcuts` if the shortcut is unavailable. This sends the draft to the local host. ADD indicates a staged preview, NONE means no evidence, NO indicates an unsupported page or draft, and SKIP means insertion could not be confirmed. Inspect the editor before retrying.
3. Expand the separate preview to check the exact outgoing text. Cancel it to send the question alone. **The site can see or sync the draft immediately upon insertion.** The extension never sends the message. It checks the document, visibility, exact URL, draft and expiry again before writing. A rendered copy with the standard intact evidence header and separator can be archived as just the new user question. Unrecognized marked copies stop capture. Export verification still requires exact original text.

Default matching is lexical. For the tested local pair append `--models local/edge` to the preparation command. The isolated launcher requires ONNX Runtime and tokenizers in its Python environment. It ignores PYTHONPATH. The smoke test with models permits development dependencies on PYTHONPATH. This one-shot host loads models on demand per command. Model errors may reduce recall to lexical matches or no result.

### Automatic recall on the current page

For both manual and automatic previews, the extension rechecks the cancel button before attaching memory. If the page removes the panel, hides it or blocks clicks at the center of the button, the extension discards the preview and leaves the site's send action alone.

While capture is active, **SEEN** means the latest folded attachment visible in this conversation already contains exactly the same evidence. Automatic recall skips that attachment. Changed evidence, explicit branch references and manual **Alt+Shift+M** still allow a preview. A canceled preview never counts as a sent attachment. This check uses the rendered page only and stores no extra history.

Append `--auto-recall` to the preparation command with `--recall-to` above. On the authorized destination press **Alt+Shift+K** once before typing. Wait for **AUTO**. Use the same shortcut to stop (**OFF**). The manual shortcut still works. The extension requests no permanent access to either site.

After a 1.5 second pause, the focused editor's draft (at least three trimmed characters) goes to the local host. This can include unfinished text. Each query checks the permit again. Editing, composing text with an IME, losing focus or switching tabs invalidates a pending insertion. The extension never blocks Send, so fast submissions can miss recall. Only a trusted plain Enter or recognized Send click on an unchanged question attaches the evidence. Edits dismiss the preview. If sending fails, check the draft before retrying.

Reloading or changing the URL stops the session, including when a homepage becomes a new conversation. To resume, the new URL must be authorized and the toggle activated again. Changing accounts at the same URL cannot be detected. Turn recall off before switching accounts or starting a blind review.

### Public editor checks

These optional checks contact the real public homepages. They open **visible, disposable** Chrome windows. Keep each window focused. After loading the page the test switches the context offline, uses synthetic opposite-platform history and a test relay to the local Python permit handler, then types without submitting. A login prompt, site challenge or missing editor can prevent this check.

```powershell
python -B -m tools.web_archive.live_smoke chatgpt
python -B -m tools.web_archive.live_smoke gemini
```

These checks cover editor behavior only. See the [installed extension test](#installed-extension-test) for the native messaging path. Signed-in checks are separate. A synthetic local packet was tested against a signed-in Gemini editor by loading the composer directly. Its first answer contained the expected random label. A subsequent read of that test conversation verified the folded display and clean question extraction. A subsequent check with the packaged extension, temporary native registration and dedicated signed-in browser verified both directions. A random label was sent to the source only. The first reply in a new destination conversation returned that label after a question with matching topic words. This does not test unrelated topics or long-term semantic recall.

Run `python -B -m tools.web_archive.uploads_smoke` for offline Gemini multi-image checks. The extension compares local previews at send time and skips ambiguous matches or changed image counts. A live two-PNG and TXT upload was read back byte-for-byte after reloading the manager.

## Check a ChatGPT page against an export

For a dedicated synthetic lab, add `--require-export` to the preparation command and import the fixture into that same lab before opening the tab. Use matching project and account values. This option accepts only ChatGPT URLs.

```powershell
python -B -m tools.web_archive.prepare D:\MemoryLab\checked --extension YOUR_EXTENSION_ID --account lab --project demo --url https://chatgpt.com/c/demo --require-export
python -B -m memory --home D:\MemoryLab\checked import demo conversations.json --binding lab
```

On every write the host checks the currently active imported text branch under the SQLite write lock. The snapshot must start with the exact same message IDs, roles and bodies. Extra IDs must be new to the export, including inactive branches and revoked IDs. Existing web history must also remain a prefix. A rejection rolls back the write and closes the port. Load the complete branch and click again after resolving the mismatch.

This verifies only the surviving imported text prefix. It cannot detect gaps beyond known history. Markdown rendering, whitespace changes and different DOM IDs may cause rejection. Status codes reveal whether a comparison succeeded. No archived text is returned. Both sources retain separate copies and revocations. Revoking an export does not remove an earlier web copy. Without the flag the first snapshot remains unchecked against exports.

### Reading verified copies

A successful checked capture with no skipped positions records a local pairing. Automatic lexical and hybrid recall and direct ChatGPT URL reads prefer the web branch when both sources are authorized. The export stays available via an explicit source, including its original timestamps. Search, title lookups and bare IDs still distinguish the two sources. If either branch changes, including reimport or revocation, the pairing expires until another checked capture succeeds. Unchecked captures never establish a pairing.

## Coverage and loss boundaries

While the archive observer is active, recognized user messages with an intact Memory evidence envelope show the question and a disclosure control. Expand it to inspect the full transmitted text. This only changes the local rendering. At send time the editor receives the combined text. The provider can retain it. Native copy, edit, exports and other devices can expose it. Pausing observation restores the original display. Signed-in ChatGPT layouts without message role markers are currently unsupported.

- Supports only exact `https://chatgpt.com/c/ID` and `https://gemini.google.com/app/ID` routes. Account switching without a URL change cannot be authenticated. The selectors are hypotheses verified on synthetic HTML only. A client redesign may cause omissions or collect unexpected rendered text.
- Requires alternating, nonempty user and assistant pairs. Stability for 1.8 seconds plus known streaming indicators is a heuristic. A long pause may admit a partial answer. Closing a tab early can lose a turn. No durable retry queue.
- The first snapshot may start partway through a virtualized conversation. Later writes require the same prefix, IDs, positions and text. Edited, regenerated or shortened histories stop capture instead of replacing the previous branch. Gemini falls back to ordinal IDs when element IDs are absent. Revoked positions retain only a hashed identifier in the position table. Full snapshots are capped at 4,000 messages and 2 MiB per native request. No original timestamps, files, hidden branches or model metadata are inferred.
- The local database is plaintext. Web captures and exported conversations use separate sources. Without a current verified pairing, authorizing both may surface duplicates and cause ambiguous links. CLI tools can expand scoped results. There is no automatic account linking or interception of Send.

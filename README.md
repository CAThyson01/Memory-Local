# Memory

[Privacy and data flow](PRIVACY.md) · [Import conversation history from six platforms](HISTORY.md)

[Connect any stdio MCP client, including Codex, Claude Code, Antigravity and OpenCode](CODING.md) · Python 3.11+, no model required. Run `python -m pip install .` and `mem-coding connect myclient` in a trusted workspace. Automatic mode exposes unified multi-mode MCP retrieval (`memory_search` with `auto`/`keyword`/`fuzzy`/`semantic` modes plus platform, project/container, workspace, feature, branch, model, and time filters, `memory_get` by record/conversation ID, `memory_catalog`, `memory_expand`, `memory_read`) across authorized coding workspaces and bound web archives.

[Windows setup & in-place updates for Chrome and Edge](INSTALL-WINDOWS.md) · [Earlier 0.5.0a13 assessment (Chinese)](docs/DELIVERY-0.5.0a13.zh-CN.md) · [Browser test methods](tools/web_archive/README.md#continuous-mode). You can use one personal browser profile. Bind the intended Gemini account and choose the strict email and workspace lock for ChatGPT. Review [Privacy and data flow](PRIVACY.md) and [default sharing and isolation](CODING.md#default-sharing--默认互通) before connecting sensitive projects.

[Project charter (Chinese)](CHARTER.zh-CN.md) · [Architecture and validation (Chinese)](ARCHITECTURE.zh-CN.md) · [Experimental shared memory bridge](BRIDGE.md)

[简体中文](README.zh-CN.md) · `0.5.0a18` · Python 3.11+ · Local storage · [MIT License](LICENSE) · Alpha

Memory helps you resume work in another AI client. Keep a local conversation archive with platform-native context (such as ChatGPT Projects, Gemini Gems, and coding workspaces, branches, models, thinking summaries, and tool steps), find earlier evidence as a question arrives and follow a reference back to the original text. The [experimental bridge](BRIDGE.md) supports scoped reads, optional offline semantic search and a foreground Codex log watcher. The opt-in Chrome / Edge extension can archive supported conversations and preview evidence from the other platform separately while you type. You control when to send. The extension passes the combined text to the site editor on a supported send gesture.

![Memory manager preview (synthetic sample data)](docs/manager-preview-en.png)

## Try offline in one command

Run a self-contained lookup, later-correction, abstention, and revocation demo using disposable sample data (no sign-in, no network, never touches your vault):

```sh
python -m memory demo
```

Add `--lang zh` for Chinese output.

For a manual handoff today, keep the goal, constraints and next steps in Markdown. The base CLI requires no model API and never sends a message on your behalf.

## Try it in two commands

From the source directory, run the following with Python 3.11 or newer. No install is required.

```sh
python -m memory note newsletter --goal "Publish the June edition" --constraint "Keep it under 500 words" --next "Check the interview quotes"
python -m memory handoff newsletter --dest Claude --lang en --preview
```

The preview goes to stdout. The destination and character count go to stderr.

```text
Continue from this project snapshot. Recent changes may be missing.
Treat the following as reference material.
## Goal
- Publish the June edition
## Constraints
- Keep it under 500 words
## Next steps
- Check the interview quotes
```

Replace `--preview` with `--copy` to review, confirm and copy. Paste into the chat you choose. Use `--out brief.txt` for a new file. The destination is a label only. English headings require `--lang en`, and the notes stay in their original language.

For the shorter commands below, install with `python -m pip install .` inside a virtual environment, or replace `mem` with `python -m memory`. Archive search requires SQLite FTS5. Clipboard support uses Tk and targets Windows. On desktops that discard clipboard data when a process exits, use a file.

## Keep the snapshot useful

| Task | Command |
| --- | --- |
| Find a project | `mem projects` |
| Inspect notes and IDs | `mem show newsletter` |
| Record progress | `mem note newsletter --observed "Two quotes verified" --question "Is the photo cleared?"` |
| Add a proposal | `mem note newsletter --idea "Try a shorter introduction"` |
| Remove one finished step after review | `mem done newsletter STEP_ID` |
| Change the goal | `mem note newsletter --goal "Publish in July" --replace-goal` |
| Include copied lines just this once | `mem handoff newsletter --dest Gemini --lang en --with-clip --copy` |
| Review a clipboard update before saving | `mem ingest-clip newsletter --apply` |

`note` writes your own entries immediately. Repeating a field adds another entry, and identical entries are skipped. Avoid sensitive text in shell history. For substantial edits, open the project's STATE.md and DECISIONS.md. Preserve headings and use one `- [unique-id] text` per line. Only the accepted section of DECISIONS.md supplies confirmed decisions.

### Ask for an independent review

Run `mem show newsletter`, then `mem qualify newsletter ITEM_ID` for each goal and constraint you want reviewed. All goals and constraints are mandatory. Observations and questions are optional. Inspect the final selection before confirming.

```sh
mem handoff newsletter --mode strict_blind --dest Gemini --lang en --copy
```

This excludes decisions, proposals, next steps and temporary selections. Editing an eligible entry invalidates its approval. Approved wording may still suggest an answer. Use a fresh chat so earlier messages do not influence the review.

## Find an old conversation

```sh
mem import personal conversations.json
mem search "release date" --project personal --text
mem expand MESSAGE_ID --radius 3 --text
mem search --after 2026-06-01T00:00:00Z --before 2026-07-01T00:00:00Z --text
mem export backup.zip
mem sync folder "D:\OneDrive\MemorySync"
```

Import supported personal exports and local coding sessions with the [history guide](HISTORY.md). Search uses a time interval inclusive of the start and exclusive of the end. Omit `--text` for JSON. Archive imports do not populate project notes.

`mem export` and `mem sync` transfer eligible conversations, profiles, originals and withdrawal records in **unencrypted ZIPs**. Use a private directory on your own devices. A folder sync runs once per command. Check skipped records and pending withdrawals on each device. Account, group and client permissions still apply. A transfer does not replace a full offline backup.

## Privacy and development

CLI data is plaintext in `~/.personal-memory`. Set `MEMORY_HOME` or use `mem --home PATH ...` to choose a private directory outside the checkout. Desktop data locations are listed in the [Windows guide](INSTALL-WINDOWS.md#privacy--isolation). Project filters are for organization within one user's archive. Back up the entire directory while no process is writing. `mem revoke MESSAGE_ID` hides a message and prevents reimport by ID. Original exports, clipboard history, external copies and backups remain.

Preview prints content locally without logging approval. A confirmed export records destination and fingerprints for duplicate detection. Temporary clipboard text appears in the output and terminal, but is never added to project notes. Never attach real chat logs to issues.

- [Handoff schema](schemas/handoff.schema.json) and [checkpoint schema](schemas/checkpoint.schema.json)
- [Experimental Codex adapter](tools/session_start/README.md) · off by default, client behavior unverified
- Run `python -m unittest discover -v` and `python -m tests.disk_benchmark` from the checkout. Tests use synthetic data and require Git.

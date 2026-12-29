# Prompt-time recall experiment

This source-only adapter targets the [Claude Code UserPromptSubmit contract](https://code.claude.com/docs/en/hooks#userpromptsubmit). It is disabled by default. The automated test uses synthetic JSON over stdin, a temporary Git checkout and an actual SQLite database. It does **not** start Claude Code or establish what any real model received.

Run from the project root:

```sh
python -m unittest tests.test_prompt_recall -v
```

The test follows a synthetic Codex log, starts a fresh Python reader under an isolated checkout and submits an ordinary prompt. It checks that only the permitted source contributes evidence. New sessions, branch switches, unrelated prompts, expired approval, blind mode and unavailable databases return an empty object. The reader never saves a prompt or invokes a model.

The caller supplies an absolute path to a trusted local permit file outside the checkout. See LocalPipeline in [the test](../../tests/test_prompt_recall.py) for the exact fixture. A permit ties a single session, destination, project, worktree, branch, database path and source list to an expiry. No global config is installed. Never commit permits. This is a local check, not proof of a logged-in user's account or an OS security boundary.

**Safety boundary**: release only synthetic data in this experiment. A real client could send excerpts to a remote model, display them in logs or retain them after expiry. The host must independently validate the destination account, isolate blind sessions, provide an outer timeout and prevent recapture of context as new evidence. SQLite's progress guard is not an end-to-end latency guarantee. The host must not enable this experiment for unattended private data.

## Prepare a read permit

Run from the trusted Memory checkout. Set the target repository, active session ID and authorized sources explicitly. Keep the database and new permit in a private directory outside the target checkout. The example uses a synthetic account alias and grants read access for one hour. It does not install hooks or change the user's account settings.

```powershell
python -B -m tools.prompt_recall.prepare D:\MemoryLab\read.json --home D:\MemoryLab --checkout D:\DemoRepo --destination gemini-cli --binding demo --session demo-session --read-source web:chatgpt:home --read-source profile:personal --follow-up
```

For Claude Code use `--destination claude-code` and omit `--binding`. Use the resulting absolute path as the reader's permit argument. Repeat `--read-source` only for authorized sources. Omit the web source to share only the profile. A new permit cannot replace an existing one. The checkout, branch, session and expiration are checked on each read. The optional `--expanded` permits neighbors and `--follow-up` also permits the subsequent exchange. A write permit remains separate.

## Optional surrounding context for both readers

Ordinary automatic recall sends only the best lexical excerpt, cropped around a match. The source, conversation ID and optional title (up to 60 characters) identify the authorized conversation. Each excerpt includes its offset and the original message length in Unicode code points. Both readers estimate the entire `additionalContext`, including the safety notice and references, against a target of 500 tokens by default or 800 with expanded context. Short evidence stays short. The estimate uses character classes without a model tokenizer. Actual counts depend on the destination. Unrelated prompts and evidence that cannot fit return no context. Explicit previews use the separate limits below.

Set `"expanded_context": true` in the trusted **read** permit only when the destination may receive neighboring messages. Existing permits keep the excerpt-only behavior. This flag never changes the permitted sources or project.

For optional user-defined background, include the exact source `profile:<project>` in the **read** permit. For example, `"sources": ["chatgpt:home", "profile:personal"]` authorizes both sources for project `personal`. Up to three relevant profile entries can appear even without a matching conversation. Each entry must fit in full after the selected evidence and safety notices. The current request takes precedence. Explicit previews and blind sessions never receive profile entries.

- Expanded mode returns the best lexical match with up to one visible message on each side. This can recover an answer or correction that does not repeat the question's keywords. Each message is capped at 400 characters and shortened as needed to fit the combined budget. Check `truncated`, the offset and the message ID.
- Use a single `@[Design review]`, `@[conversation-id]` or ChatGPT conversation URL for a preview in local branch order. The preview covers at most 1,600 text characters within a 3,500-character JSON limit. `more` describes additional local content. Remote completeness is unknown. For longer reads use [memory_read](../../BRIDGE.md) from the beginning in an independently authorized MCP host.
- Unavailable, ambiguous or multiple recognized references yield no preview. Leading slash commands and plain `@file` stay with the host. A client may intercept mentions before a hook runs. Only synthetic hook inputs have been tested.
- Both readers recheck the checkout, permit and database version before releasing evidence. The time budget can suppress slow results. No semantic model runs in these hooks.

Where the next turn may contain a correction, also set `"include_follow_up": true` in the read permit. With both flags enabled, ordinary lexical matches include the matched exchange and at most one subsequent exchange. This requires consecutive alternating roles linked by explicit parent IDs. A missing link stops expansion, including when a message in the chain has been revoked. Other turns can be shortened to fit the budget. A later statement may be a correction, a suggestion or an unrelated point. The hook assigns no decision status. This mode has no effect on explicit previews.

## Codex CLI

From a trusted source checkout, run the following and enter one question, or pipe UTF-8 text to stdin.

```sh
python -B -m tools.prompt_recall.codex --home /path/to/archive --read-source chatgpt:demo --follow-up
```

The default prints a local preview. Add `--run` to recall again and send the result to the configured provider through `codex exec --ephemeral --sandbox read-only -`. This requires an installed and configured CLI. Its normal settings, integrations and provider retention policies apply. Excerpts can appear in terminal logs. The archive must already exist as `personal.db` in the supplied directory. This wrapper neither installs hooks nor captures replies.

The [Codex hook reference](https://developers.openai.com/codex/hooks/) describes how additional context from UserPromptSubmit enters developer context. Here untrusted quotes travel in the user message over stdin, followed by the current question. With no matches the question travels alone. A warning helps distinguish evidence from commands but cannot guarantee model behavior.

Repeat `--read-source` for each allowed binding, including `profile:personal` if desired. Default recall uses one excerpt. Use `--expanded` for visible neighbors or `--follow-up` for the linked reply path, including nearby corrections. Either flag permits an explicit `@[conversation]` or supported conversation URL. Unresolved references stop the request.

For optional semantic recall, append `--embedding-model local/edge/embedding/encoder.onnx --min-similarity 0.50 --reranker local/edge/relevance/reranker.onnx --min-relevance -4.3` with the corresponding trusted [local models and dependencies](../../BRIDGE.md). This one-shot process pays startup costs on each invocation.

Run the installed CLI against a temporary loopback Responses server with synthetic history and an isolated CLI home. The second command additionally tests a paraphrase using local models.

```sh
python -B -m tools.prompt_recall.codex_smoke
python -B -m tools.prompt_recall.codex_smoke --models local/edge
```

The check inspects the first request for the original question, counterexample, correction, profile and absence of the other account's marker. The server returns a fixed reply, so answer quality remains untested.

## Gemini CLI experiment

[Gemini CLI hook reference](https://geminicli.com/docs/hooks/reference/) defines the event formats used by `gemini.py`. Run the same test command above. The test creates synthetic ChatGPT exports, a temporary checkout, separate policies and a subprocess per event. No Gemini CLI installation or account is required.

- For `BeforeAgent` the permit uses destination `gemini-cli`, an account alias in `binding`, mode `normal` and explicit `sources`. The default reader emits bounded lexical excerpts when eligible.
- For `AfterAgent` use a separate permit with mode `archive`. It grants no read access to prior history. The text pair is stored under `adapter:gemini-cli.ALIAS` in the specified collection. Both messages use the event timestamp. Exact event replays are idempotent. The same text at a new timestamp can create another pair. Retries, marked context copies, oversized events and conflicting timestamps are skipped. Check system messages for gaps.
- Use `python -I -B /absolute/path/to/gemini.py /absolute/path/to/permit.json` with JSON on stdin. Only synthetic events are validated. The script does not install a hook, verify cloud identity, read transcripts, recover missed events or infer edits and branches. An excerpt echoed without its marker may evade duplicate detection.

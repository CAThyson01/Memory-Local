import test from "node:test"
import assert from "node:assert/strict"
import childProcess from "node:child_process"
import plugin from "../memory/opencode.js"

async function fixture(t, infoOverrides = {}) {
  const hooks = {}, calls = []
  const info = { location: { directory: "/project" }, ...infoOverrides }
  const history = [{ type: "user", id: "one", text: "问题", files: ["private"], agent: "coder" }]
  t.mock.method(childProcess, "execFile", (exe, args, options, callback) => ({
    stdin: {
      on() {},
      end(input) {
        calls.push([exe, args, options.cwd, JSON.parse(input)])
        callback(null, JSON.stringify({ hookSpecificOutput: { additionalContext: "note" } }))
      }
    }
  }))
  await plugin.setup({
    location: { directory: "/project" },
    session: {
      hook: (key, callback) => { hooks[key] = callback },
      get: async () => info,
      context: async () => history
    }
  })
  const request = { sessionID: "s", system: [] }
  return { hooks, calls, history, request, info }
}

test("OpenCode injects into the model request only and saves visible reply text once", async t => {
  const { hooks, calls, history, request } = await fixture(t, {
    projectID: "proj-1",
    title: "Refactor OpenCode",
  })
  const before = structuredClone(history)
  await hooks.context(request)
  await hooks.context(request)
  assert.deepEqual(request.system, [{ type: "text", text: "note" }])
  assert.deepEqual(history, before)
  history.push({
    type: "assistant",
    modelID: "claude-sonnet-4-5",
    providerID: "anthropic",
    agent: "coder",
    content: [
      { type: "tool", tool: "read_file", state: { input: { path: "a.py" }, output: "ok" } },
      { type: "reasoning", text: "private" },
      { type: "reasoning", summary: "Checking the selected file." },
      { type: "reasoning", text: "ignored", synthetic: true },
      { type: "text", text: "回答" }
    ]
  })
  await hooks["experimental.idle"](request)
  await hooks["experimental.idle"](request)
  const event = fields => ["mem-coding", ["hook", "opencode"], "/project",
    {
      session_id: "s",
      turn_id: "one",
      cwd: "/project",
      directory: "/project",
      projectID: "proj-1",
      title: "Refactor OpenCode",
      agent: "coder",
      ...fields
    }]
  assert.deepEqual(calls, [
    event({ hook_event_name: "UserPromptSubmit", prompt: "问题" }),
    event({
      hook_event_name: "Stop",
      last_assistant_message: "回答",
      modelID: "claude-sonnet-4-5",
      providerID: "anthropic",
      tool_events: [
        { type: "tool", tool: "read_file", input: { path: "a.py" }, output: "ok" },
        { type: "reasoning", summary: "Checking the selected file." }
      ]
    })
  ])
})

test("OpenCode keeps safe intermediate tool details without private parts, source or logs", async t => {
  const { hooks, calls, history, request } = await fixture(t)
  await hooks.context(request)
  history.push({
    type: "assistant", finish: "tool-calls", content: [
      { type: "tool", tool: "edit", state: { input: { file_path: "src/example.py", content: "private source" },
        output: "private log" + "x".repeat(8000) } },
      { type: "tool", tool: "run", state: { input: { command: "python private.py" },
        output: "api_key=private" } },
      { type: "tool", tool: "read", input: { path: "/home/private/db" }, output: { contents: "private" } },
      { type: "tool", tool: "private", hidden: true },
      { type: "reasoning", summary: "private", visibility: "internal" },
      { type: "reasoning", text: "private" },
    ]
  }, {
    type: "assistant", content: [
      { type: "text", text: "private", redacted: true },
      { type: "text", text: "done" },
    ]
  })
  await hooks["experimental.idle"](request)
  assert.equal(calls.length, 2)
  assert.equal(calls[1][3].last_assistant_message, "done")
  assert.deepEqual(calls[1][3].tool_events, [
    { type: "tool", tool: "edit", input: { file_path: "src/example.py" } },
    { type: "tool", tool: "run", input: { command: "python" } },
    { type: "tool", tool: "read" },
  ])
  assert.doesNotMatch(JSON.stringify(calls), /private/)
})

test("OpenCode skips other workspaces, child sessions and failed reads", async t => {
  const { hooks, calls, request, info } = await fixture(t)
  info.parentID = "parent"
  await hooks.context(request)
  delete info.parentID
  info.location.directory = "/other"
  await hooks.context(request)
  delete info.location
  await hooks.context(request)
  assert.deepEqual(calls, [])
  assert.deepEqual(request.system, [])
})

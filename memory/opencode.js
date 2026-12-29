// OpenCode 2.6 server plugin. Place in .opencode/plugins/ in a trusted project.
import childProcess from "node:child_process"

function hook(cwd, event) {
  return new Promise(resolve => {
    const child = childProcess.execFile("mem-coding", ["hook", "opencode"],
      { cwd, windowsHide: true, timeout: 4000, maxBuffer: 65536 },
      (error, stdout) => {
        try {
          resolve(error ? undefined : JSON.parse(stdout).hookSpecificOutput?.additionalContext)
        } catch {
          resolve()
        }
      })
    child.stdin.on("error", () => resolve())
    child.stdin.end(JSON.stringify({ ...event, cwd }) + "\n")
  })
}

function visible(part) {
  return part && typeof part === "object" && !part.synthetic && !part.ignored &&
    !part.hidden && !part.isHidden && !part.private && !part.redacted && !part.isMeta &&
    !["private", "hidden", "internal"].includes(part.visibility) && part.channel !== "analysis"
}

function cleanString(value, limit = 160) {
  if (typeof value !== "string" || value.length > limit || !value.trim() ||
      /(?:password|passwd|api[_-]?key|secret|token|authorization|cookie|密码)["']?\s*[:=]|bearer\s+\S+|-----BEGIN .*PRIVATE KEY|(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,}|base64,|\[ctx_inject|[a-z]:[\\/]|\/(?:home|Users)\/|[A-Za-z0-9+/=_-]{96,}/i.test(value)) return
  return value.trim()
}

function toolInput(input) {
  // Send only known relative file references and the command name to the local hook.
  if (!input || typeof input !== "object") return
  const out = {}
  for (const key of ["Path", "path", "file_path", "file", "CommandLine", "command", "cmd"]) {
    const value = cleanString(input[key], 240)
    if (!value) continue
    if (["CommandLine", "command", "cmd"].includes(key)) {
      const command = value.split(/\s+/, 1)[0]
      if (/^[\w.-]{1,80}$/.test(command)) out[key] = command
    } else if (/^[\p{L}\p{N}_. -][\p{L}\p{N}_./\\ -]*$/u.test(value) && !value.split(/[\\/]/).includes("..")) {
      out[key] = value
    }
  }
  return Object.keys(out).length ? out : undefined
}

function sessionMeta(info, dir, msg) {
  const out = {}
  const fields = {
    directory: dir,
    projectID: cleanString(info.projectID, 160),
    parentID: cleanString(info.parentID, 160),
    title: cleanString(info.title, 180),
    modelID: cleanString(msg?.modelID ?? msg?.model?.modelID ?? info.modelID, 120),
    providerID: cleanString(msg?.providerID ?? msg?.model?.providerID ?? info.providerID, 80),
    agent: cleanString(msg?.agent ?? info.agent, 80),
  }
  for (const [k, v] of Object.entries(fields)) {
    if (v !== undefined) out[k] = v
  }
  return out
}

function extractToolEvents(parts, events) {
  if (!Array.isArray(parts)) return
  for (const part of parts) {
    if (events.length >= 24) break
    if (!visible(part)) continue
    if (part.type === "reasoning") {
      const summary = cleanString(part.summary, 3480)
      if (summary) events.push({ type: "reasoning", summary })
    } else if (["tool", "tool-invocation", "tool_use", "tool-result", "tool_result"].includes(part.type)) {
      if (part.state && !visible(part.state)) continue
      const item = { type: part.type }
      const tool = cleanString(part.tool ?? part.name, 80)
      if (tool) item.tool = tool
      const input = toolInput(part.state?.input ?? part.input ?? part.args)
      if (input) item.input = input
      const output = cleanString(part.state?.output ?? part.output ?? part.result, 512)
      if (output) item.output = output
      if (item.tool || item.input || item.output) events.push(item)
    }
  }
}

export default {
  id: "memory-local",
  async setup({ location, session }) {
    const cwd = location.directory
    const pending = new Map()

    async function sessionState(sessionID) {
      const info = await session.get({ sessionID })
      const dir = info.location?.directory ?? info.directory
      if (info.parentID || dir !== cwd) return null
      return { info, dir, history: await session.context({ sessionID }) }
    }

    await session.hook("context", async ({ sessionID, system }) => {
      try {
        const state = await sessionState(sessionID)
        if (!state) return
        const user = state.history.findLast(m => m.type === "user" || m.type === "assistant")
        if (user?.type !== "user" || !visible(user) || !user.id || !user.text?.trim() ||
            (user.sessionID && user.sessionID !== sessionID) || pending.get(sessionID) === user.id) return
        // Only retain the identifier across model steps, never the returned private context.
        if (pending.size >= 128) pending.delete(pending.keys().next().value)
        pending.set(sessionID, user.id)
        const text = await hook(cwd, {
          hook_event_name: "UserPromptSubmit",
          session_id: sessionID,
          turn_id: user.id,
          prompt: user.text,
          ...sessionMeta(state.info, state.dir, user),
        })
        if (typeof text === "string" && text.trim()) system.push({ type: "text", text })
      } catch {
        // A missing local installation or unavailable session must not block a prompt.
      }
    })

    await session.hook("experimental.idle", async ({ sessionID }) => {
      const id = pending.get(sessionID)
      if (!id) return
      pending.delete(sessionID)
      try {
        const state = await sessionState(sessionID)
        if (!state) return
        const user = state.history.findLastIndex(m => m.type === "user")
        if (user < 0 || state.history[user].id !== id) return
        const replies = state.history.slice(user + 1).filter(m => m.type === "assistant")
        const reply = replies.at(-1)
        if (!visible(reply) || reply.summary || reply.error || reply.finish === "tool-calls" ||
            replies.some(m => m.sessionID && m.sessionID !== sessionID)) return
        const parts = Array.isArray(reply.content) ? reply.content : []
        const text = parts.filter(p => visible(p) && p.type === "text" && typeof p.text === "string")
          .map(p => p.text).join("\n")
        const toolEvents = []
        for (const step of replies) {
          if (visible(step) && !step.error && !step.summary) extractToolEvents(step.content, toolEvents)
        }
        if (text.trim()) {
          const payload = {
            hook_event_name: "Stop",
            session_id: sessionID,
            turn_id: id,
            last_assistant_message: text,
            ...sessionMeta(state.info, state.dir, reply),
          }
          if (toolEvents.length) payload.tool_events = toolEvents
          await hook(cwd, payload)
        }
      } catch {
        // Do not forward exceptions or raw messages into logs.
      }
    })
  }
}

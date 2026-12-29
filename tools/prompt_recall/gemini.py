"""Offline Gemini CLI hook experiment. Use separate permits for reads and writes."""
import json
from pathlib import Path
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from memory.archive import Archive, _key, _timestamp, _is_copy
from memory.shared import _identifier
from tools.prompt_recall.common import authorize, recall_context, read


def capture(event, policy):
    grant = authorize(event, policy, "gemini-cli", "AfterAgent", "archive")
    if not grant or event.get("stop_hook_active") is not False:
        return False
    permit, raw, path = grant
    source = "adapter:" + _identifier("gemini-cli." + _identifier(permit["binding"]))
    session = _identifier(event["session_id"])
    project = _identifier(permit["project"])
    prompt, response = event["prompt"], event["prompt_response"]
    if not isinstance(response, str) or not response.strip():
        return False
    registry = path.parent / "outgoing.jsonl"
    copies = set()
    if registry.exists():
        with registry.open(encoding="utf-8") as file:
            copies.update(json.loads(line)["digest"] for line in file)
    if _is_copy(prompt, copies) or _is_copy(response, copies):
        return False
    stamp = event["timestamp"]
    if not isinstance(stamp, str):
        return False
    ts = _timestamp(stamp)
    # The event has no turn ID. Exact replays share a key. Never overwrite another turn.
    turn = _key(session, ts, prompt, response)
    entries = [(turn+"-q", None, "user", prompt, stamp, ts*2, False),
               (turn+"-a", turn+"-q", "assistant", response, stamp, ts*2+1, False)]

    def recheck(db):
        if read(policy, 8192) != raw or time.time() >= permit["expires"]:
            raise ValueError("Capture permission changed")
        if db.execute("""SELECT 1 FROM messages WHERE cid=? AND pos IN (?,?) AND node NOT IN (?,?)""",
                      (_key(source, session), ts*2, ts*2+1, turn+"-q", turn+"-a")).fetchone():
            raise ValueError("Ambiguous event timestamp")

    Archive(path, copies)._ingest(project, source, lambda _:
        [(source, (session, session, entries))], append=True, finalize=recheck)
    return True


def render(event, policy):
    if event.get("hook_event_name") == "AfterAgent":
        if capture(event, policy):
            return {}
        return {"systemMessage": "Memory skipped this turn. Check archive permission and event coverage."}
    context = recall_context(event, policy, "gemini-cli", "BeforeAgent")
    if not context:
        return {}
    return {"hookSpecificOutput": {"additionalContext": context}}


def main():
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError("Oversize event")
        output = render(json.loads(data), Path(sys.argv[1]))
    except Exception:
        output = {"systemMessage": "Memory unavailable for this event."}
    print(json.dumps(output))


if __name__ == "__main__":
    main()

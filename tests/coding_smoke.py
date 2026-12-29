"""Black-box test for installed wheel, frozen executable or source checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib


def rpc(command, work, env, name, **args):
    events = [
        dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
        dict(method="notifications/initialized"),
        dict(id=2, method="tools/list"),
        dict(id=3, method="tools/call", params=dict(name=name, arguments=args)),
    ]
    lines = "".join(json.dumps(dict(jsonrpc="2.0", **e)) + "\n" for e in events)
    result = subprocess.run(command, input=lines.encode(), cwd=work, env=env,
                            stdout=subprocess.PIPE, check=True, timeout=20)
    init, listing, reply = [json.loads(line)["result"] for line in result.stdout.splitlines()]
    assert init["protocolVersion"] == "2025-06-18"
    assert name in {t["name"] for t in listing["tools"]}
    assert not reply["isError"], reply
    return json.loads(reply["content"][0]["text"])


def smoke(prefix, absolute=False):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "demo 测试"
        work.mkdir()
        env = dict(os.environ, MEMORY_HOME=str(Path(tmp) / "private"), PYTHONUTF8="1")
        def connect(*args):
            return subprocess.check_output([*prefix, "connect", *args], cwd=work, env=env, timeout=20)
        flags = ["--absolute"] if absolute else []
        connect("codex", "claude", "antigravity", "opencode", "--install", "--allow-save", *flags)
        def spec(obj):
            return [obj["command"], *obj["args"]]
        codex = spec(tomllib.loads((work / ".codex/config.toml").read_text("utf8"))["mcp_servers"]["memory_local"])
        def client(path):
            return spec(json.loads((work / path).read_bytes())["mcpServers"]["memory_local"])
        opencode = json.loads((work / "opencode.json").read_bytes())["mcp"]["servers"]["memory_local"]["command"]
        generic = spec(json.loads(connect("sample-agent", *flags)))
        if not absolute:
            assert generic == ["mem-coding", "serve", "sample-agent"]
        def call(command, name, **args):
            return rpc(command, work, env, name, **args)
        note = "orchard_alpha 已通过离线测试"
        assert call(codex, "memory_handoff", note=note)["saved"]
        assert note in str(call(client(".mcp.json"), "memory_recall", query="orchard_alpha"))
        assert note in str(call(client(".agents/mcp_config.json"), "memory_latest"))
        assert call(opencode, "memory_handoff", note="follow-up beta")["saved"]
        assert "follow-up beta" in str(call(generic, "memory_latest"))
        if not absolute:
            connect("codex", "opencode", "--install", "--capture")
            connect("claude", "--install", "--auto")
            assert (work / ".opencode/plugins/memory.js").is_file()
            def hook(client, event, **fields):
                data = dict(hook_event_name=event, cwd=str(work), session_id="sample", **fields)
                return subprocess.check_output([*prefix, "hook", client], cwd=work, env=env,
                                               input=json.dumps(data).encode(), timeout=15)
            assert not hook("codex", "UserPromptSubmit", prompt="sample_task")
            assert not hook("codex", "Stop", last_assistant_message="violet_809")
            reply = hook("claude", "UserPromptSubmit", prompt="sample_task")
            assert "violet_809" in json.loads(reply)["hookSpecificOutput"]["additionalContext"]
        assert not list(work.rglob("*.db"))


if __name__ == "__main__":
    smoke(sys.argv[1:], absolute=sys.argv[1:] != ["mem-coding"])
    print("Project handoff smoke passed")

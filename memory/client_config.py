"""Surgical global MCP and hook configuration for supported coding clients.

Updates only Memory's own `memory_local` MCP server and hook entries across
Codex, Claude Code, Antigravity, and OpenCode without touching any unrelated
user settings, servers, or hooks.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
import tomllib
from tempfile import NamedTemporaryFile

CLIENTS = ("codex", "claude", "antigravity", "opencode")


def _command_args(command, args):
    if not isinstance(command, str) or not isinstance(args, list):
        return None
    name = command.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in ("mem-coding", "mem-coding.exe"):
        return args
    if name == "memory.exe" and args[:1] == ["coding"]:
        return args[1:]
    if (re.fullmatch(r"python(?:w)?(?:\d+(?:\.\d+)?)?(?:\.exe)?", name)
            and args[:2] == ["-I", "-B"] and len(args) >= 3 and isinstance(args[2], str)
            and re.fullmatch(r"(?i)(?:[a-z]:)?/.+/app/memory/coding\.py", args[2].replace("\\", "/"))):
        return args[3:]
    return None


def _is_memory_hook(command, client):
    # Match the complete invocation. A shell comment or an argument mentioning
    # "mem-coding hook" is not a Memory hook.
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return False
    parts = [t[1:-1] if len(t) > 1 and t[0] in ("'", '"') and t[0] == t[-1] else t for t in tokens]
    return bool(parts) and _command_args(parts[0], parts[1:]) == ["hook", client]


def _check_server(servers, client):
    if not isinstance(servers, dict):
        raise ValueError("Unsupported MCP configuration")
    if "memory_local" not in servers:
        return
    server = servers["memory_local"]
    command = server.get("command") if isinstance(server, dict) else None
    if isinstance(command, list) and command:
        args = _command_args(command[0], command[1:])
    else:
        args = _command_args(command, server.get("args", []) if isinstance(server, dict) else [])
    # Very early mem-coding registrations sometimes omitted the arguments.
    if args not in ([], ["serve", client]):
        raise ValueError("The memory_local name is already used by another server or workspace")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as stage:
        stage.write(raw)
        tmp = Path(stage.name)
    try:
        for delay in (0.025, 0.05, 0.1, 0.2):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                time.sleep(delay)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_config(path):
    if path.is_symlink():
        raise ValueError("Refusing to replace a linked configuration")
    return path.read_bytes() if path.exists() else None


def _apply(changes, previous):
    """Protect concurrent edits and restore earlier files on later write failure."""
    written = []
    try:
        for path, text in changes.items():
            if _read_config(path) != previous[path]:
                raise OSError("Client settings changed during setup. Close the tool and retry.")
            if text is None:
                path.unlink(missing_ok=True)
            elif text.encode("utf8") != previous[path]:
                _atomic_write(path, text)
            else:
                continue
            written.append(path)
    except OSError:
        for path in reversed(written):
            # Never roll back over a newer edit made by the client.
            current = _read_config(path)
            planned = changes[path]
            if current != (planned.encode("utf8") if planned is not None else None):
                continue
            if previous[path] is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write(path, previous[path].decode("utf8"))
        raise
    return bool(changes)


def _read_json_dict(raw) -> dict:
    if raw is None:
        return {}

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate keys in client settings")
        return result

    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object in client settings")
    return data


def cli_spec(install_root: Path | str | None = None, *, prefer_exe: bool = False,
             absolute: bool = False) -> dict:
    """Use the runtime we actually installed, including source-only Windows installs."""
    command, prefix = "mem-coding", []
    app = Path(install_root).expanduser().resolve() / "app" if install_root is not None else None
    if app and ((app / "Memory.exe").is_file() or prefer_exe):
        command, prefix = (app / "Memory.exe").as_posix(), ["coding"]
    elif getattr(sys, "frozen", False) and Path(sys.executable).name.lower() == "memory.exe":
        command, prefix = Path(sys.executable).resolve().as_posix(), ["coding"]
    elif absolute or (app and (app / "memory/coding.py").is_file()):
        script = app / "memory/coding.py" if app else Path(__file__).with_name("coding.py").resolve()
        interpreter = Path(sys.executable).absolute()
        if interpreter.name.lower() == "pythonw.exe":
            interpreter = interpreter.with_name("python.exe")
        command, prefix = interpreter.as_posix(), ["-I", "-B", script.as_posix()]

    def quote(value):
        # Text hooks run in a host-selected shell. Do not expand variables or
        # command substitutions in an installation path.
        if any(ch in value for ch in '"%$`\r\n'):
            raise ValueError("Choose an installation path without shell expansion characters")
        return value if re.fullmatch(r"[\w./:+-]+", value) else f'"{value}"'

    program = " ".join(quote(part) for part in [command, *prefix])
    return {
        "command": command,
        "prefix": program,
        "serve_args": lambda client: [*prefix, "serve", client],
        "hook_command": lambda client: f"{program} hook {client}",
        "opencode_command": [command, *prefix, "serve", "opencode"],
        "opencode_hook_exe": command,
        "opencode_hook_args": [*prefix, "hook", "opencode"],
    }


def _strip_codex_memory_blocks(text: str) -> str:
    """Remove only [mcp_servers.memory_local] and Memory's [[hooks.*]] blocks."""
    expected = tomllib.loads(text)
    servers = expected.get("mcp_servers", {})
    _check_server(servers, "codex")
    if "memory_local" in servers:
        del servers["memory_local"]
    hooks = expected.get("hooks")
    if isinstance(hooks, dict):
        for event in ("UserPromptSubmit", "Stop"):
            entries = hooks.get(event)
            if not isinstance(entries, list):
                continue
            kept = _filter_hooks(entries, "codex")
            if kept:
                hooks[event] = kept
            elif entries:
                del hooks[event]
    lines = text.splitlines(keepends=True)
    blocks: list[tuple[str | None, list[str]]] = []
    cur_header: str | None = None
    cur_lines: list[str] = []
    header_re = re.compile(r"^\s*(\[\[?[^\]]+\]\]?)\s*(?:#.*)?$")
    for line in lines:
        match = header_re.match(line)
        if match:
            blocks.append((cur_header, cur_lines))
            cur_header = match.group(1).strip()
            cur_lines = [line]
        else:
            cur_lines.append(line)
    blocks.append((cur_header, cur_lines))

    kept: list[str] = []
    for header, blines in blocks:
        if header is None:
            kept.extend(blines)
            continue
        if header == "[mcp_servers.memory_local]" or header.startswith("[mcp_servers.memory_local."):
            continue
        if header in ("[[hooks.UserPromptSubmit]]", "[[hooks.Stop]]"):
            event = header[8:-2]
            entries = tomllib.loads("".join(blines))["hooks"][event]
            if not _filter_hooks(entries, "codex"):
                continue
        kept.extend(blines)
    cleaned = "".join(kept)
    # The line-oriented edit must preserve the meaning of every other TOML
    # value, including multiline strings and mixed hook arrays.
    actual = tomllib.loads(cleaned)
    for doc in (actual, expected):
        for field in ("mcp_servers", "hooks"):
            if doc.get(field) == {}:
                del doc[field]
    if actual != expected:
        raise ValueError("Cannot safely edit this Codex configuration automatically")
    return cleaned


def _codex_block(spec: dict) -> str:
    cmd = json.dumps(spec["command"], ensure_ascii=False)
    args = json.dumps(spec["serve_args"]("codex"), ensure_ascii=False)
    hook_cmd = json.dumps(spec["hook_command"]("codex"), ensure_ascii=False)
    return (
        "[mcp_servers.memory_local]\n"
        f"command = {cmd}\n"
        f"args = {args}\n"
        'env_vars = ["MEMORY_HOME", "MEMORY_WEB_HOME"]\n'
        "\n"
        "[[hooks.UserPromptSubmit]]\n"
        f'hooks = [{{ type = "command", command = {hook_cmd}, timeout = 5 }}]\n'
        "\n"
        "[[hooks.Stop]]\n"
        f'hooks = [{{ type = "command", command = {hook_cmd}, timeout = 5 }}]\n'
    )


def configure_codex(spec: dict, *, home: Path, enabled: bool = True, only_existing: bool = False) -> bool:
    codex_dir = Path(os.getenv("CODEX_HOME") or (home / ".codex")) if home == Path.home() else (home / ".codex")
    config_path = codex_dir / "config.toml"
    previous = {config_path: _read_config(config_path)}
    original = (previous[config_path] or b"").decode("utf-8-sig")
    base = _strip_codex_memory_blocks(original)
    if only_existing and base == original:
        return False
    if not enabled:
        return base != original and _apply({config_path: base}, previous)
    sep = "\n" if base and not base.endswith("\n") else ""
    updated = (base + sep + _codex_block(spec)) if base else _codex_block(spec)
    tomllib.loads(updated)
    return _apply({config_path: updated}, previous)


def _filter_hooks(entries: list, client: str) -> list:
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        sub = entry.get("hooks")
        if isinstance(sub, list):
            remaining = [h for h in sub if not (isinstance(h, dict) and _is_memory_hook(h.get("command"), client))]
            if remaining:
                item = dict(entry)
                item["hooks"] = remaining
                kept.append(item)
            elif not sub:
                kept.append(entry)
        else:
            kept.append(entry)
    return kept


def _server_edit(data, spec, client, enabled):
    servers = data.get("mcpServers", {})
    _check_server(servers, client)
    if not enabled:
        return servers.pop("memory_local", None) is not None
    entry = servers.setdefault("memory_local", {})
    if client == "claude":
        entry.setdefault("type", "stdio")
        entry.setdefault("env", {})
    entry.update(command=spec["command"], args=spec["serve_args"](client))
    data["mcpServers"] = servers
    return True


def _json(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def configure_claude(spec: dict, *, home: Path, enabled: bool = True, only_existing: bool = False) -> bool:
    claude_dir = Path(os.getenv("CLAUDE_CONFIG_DIR") or (home / ".claude")) if home == Path.home() else (home / ".claude")
    claude_json = home / ".claude.json"
    settings_json = claude_dir / "settings.json"
    previous = {p: _read_config(p) for p in (claude_json, settings_json)}
    data = _read_json_dict(previous[claude_json])
    settings = _read_json_dict(previous[settings_json])
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Unsupported Claude hooks")
    servers = data.get("mcpServers", {})
    found = isinstance(servers, dict) and "memory_local" in servers
    changes = {}
    if _server_edit(data, spec, "claude", enabled):
        changes[claude_json] = _json(data)
    hooks_changed = False
    for event in ("UserPromptSubmit", "Stop"):
        existing = hooks.get(event, [])
        if not isinstance(existing, list):
            raise ValueError("Unsupported Claude hook event")
        cleaned = _filter_hooks(existing, "claude")
        if cleaned != existing:
            found = True
        if enabled:
            cleaned.append({"hooks": [{"type": "command", "command": spec["hook_command"]("claude"), "timeout": 5}]})
        if enabled or cleaned != existing:
            hooks_changed = True
            if cleaned:
                hooks[event] = cleaned
            else:
                del hooks[event]
    if only_existing and not found:
        return False
    if hooks_changed:
        settings["hooks"] = hooks
        changes[settings_json] = _json(settings)
    return _apply(changes, previous)


def _agy_targets(home: Path) -> tuple[list[Path], Path]:
    mcp_paths: list[Path] = []
    primary = home / ".gemini/config/mcp_config.json"
    alt = home / ".gemini/antigravity/mcp_config.json"
    if primary.is_file() or (home / ".gemini/config").is_dir() or not alt.is_file():
        mcp_paths.append(primary)
    if alt.is_file():
        mcp_paths.append(alt)
    hooks_path = home / ".gemini/config/hooks.json"
    return mcp_paths, hooks_path


def configure_antigravity(spec: dict, *, home: Path, enabled: bool = True, only_existing: bool = False) -> bool:
    mcp_paths, hooks_path = _agy_targets(home)
    changes = {}
    previous = {p: _read_config(p) for p in (*mcp_paths, hooks_path)}
    hooks = _read_json_dict(previous[hooks_path])
    found = "memory_local" in hooks
    if found:
        block = hooks["memory_local"]
        if (not isinstance(block, dict) or set(block) - {"PreInvocation", "Stop"}
                or any(not isinstance(entries, list)
                       or any(not isinstance(item, dict) or not _is_memory_hook(item.get("command"), "antigravity")
                              for item in entries) for entries in block.values())):
            raise ValueError("The memory_local hook name is already in use")
    for path in mcp_paths:
        data = _read_json_dict(previous[path])
        servers = data.get("mcpServers", {})
        found |= isinstance(servers, dict) and "memory_local" in servers
        if _server_edit(data, spec, "antigravity", enabled):
            changes[path] = _json(data)
    if only_existing and not found:
        return False
    if enabled:
        cmd = {"type": "command", "command": spec["hook_command"]("antigravity"), "timeout": 5}
        hooks["memory_local"] = {"PreInvocation": [cmd], "Stop": [dict(cmd)]}
        changes[hooks_path] = _json(hooks)
    elif "memory_local" in hooks:
        del hooks["memory_local"]
        changes[hooks_path] = _json(hooks)
    return _apply(changes, previous)


def _opencode_template():
    src = Path(__file__).with_name("opencode.js")
    if not src.is_file() and getattr(sys, "frozen", False):
        src = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "memory/opencode.js"
    return src.read_text(encoding="utf-8")


def _opencode_plugin_source(spec: dict) -> str:
    text = _opencode_template()
    if spec["opencode_hook_exe"] != "mem-coding":
        text = text.replace(
            'childProcess.execFile("mem-coding", ["hook", "opencode"]',
            f'childProcess.execFile({json.dumps(spec["opencode_hook_exe"])}, {json.dumps(spec["opencode_hook_args"])}',
        )
    return text


_LEGACY_OPENCODE_DIGESTS = frozenset({
    "b277d6f8872261dbc3dfc6d2e2766d25a901f7246abba6c94d2bbf28c55f2167",
    "c330c4d7ab9e4023065dd23217f19163764978fdd1488eb4ec02cc89d0c1f07c",
})


def _managed_plugin(raw):
    # A matching filename or plugin ID alone is not proof of ownership. Ignore
    # the executable path, which is the only installation-specific line.
    if raw is None:
        return False
    try:
        existing = raw.decode("utf8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return False
    if sha256(existing.encode("utf-8")).hexdigest() in _LEGACY_OPENCODE_DIGESTS:
        return True
    match = re.search(r'childProcess\.execFile\(("(?:[^"\\]|\\.)*"), (\[[^\n]+\]),', existing)
    if not match:
        return False
    try:
        if _command_args(json.loads(match[1]), json.loads(match[2])) != ["hook", "opencode"]:
            return False
    except (ValueError, RecursionError):
        return False
    normalized = (existing[:match.start()] + 'childProcess.execFile("mem-coding", ["hook", "opencode"],'
                  + existing[match.end():])
    if normalized == _opencode_template().replace("\r\n", "\n"):
        return True
    return sha256(normalized.encode("utf-8")).hexdigest() in _LEGACY_OPENCODE_DIGESTS


def configure_opencode(spec: dict, *, home: Path, enabled: bool = True, only_existing: bool = False) -> bool:
    oc_dir = home / ".config/opencode"
    oc_json = oc_dir / "opencode.json"
    plugin_path = oc_dir / "plugins/memory.js"
    previous = {p: _read_config(p) for p in (oc_json, plugin_path)}
    managed = _managed_plugin(previous[plugin_path])
    data = _read_json_dict(previous[oc_json])
    mcp = data.get("mcp", {})
    _check_server(mcp, "opencode")
    servers = mcp.get("servers", {})
    _check_server(servers, "opencode")
    found = "memory_local" in mcp or "memory_local" in servers
    if only_existing and not (found or managed):
        return False
    changes = {}
    if enabled:
        if previous[plugin_path] is not None and not managed:
            raise ValueError("An existing OpenCode plugin already uses memory.js")
        if "memory_local" in mcp and "servers" not in mcp:
            target = mcp
        else:
            target = mcp.setdefault("servers", {})
            mcp.pop("memory_local", None)
        target.setdefault("memory_local", {}).update(type="local", command=spec["opencode_command"])
        data["mcp"] = mcp
        changes[oc_json] = _json(data)
        changes[plugin_path] = _opencode_plugin_source(spec)
    else:
        if found:
            for target in (servers, mcp):
                target.pop("memory_local", None)
            changes[oc_json] = _json(data)
        if managed:
            changes[plugin_path] = None
    return _apply(changes, previous)


_HANDLERS = {
    "codex": configure_codex,
    "claude": configure_claude,
    "antigravity": configure_antigravity,
    "opencode": configure_opencode,
}


def configure_clients(
    clients,
    *,
    install_root: Path | str | None = None,
    home: Path | str | None = None,
    enabled: bool = True,
    only_existing: bool = False,
    prefer_exe: bool = False,
) -> dict[str, str]:
    """Configure or remove Memory MCP & hooks for the given coding clients."""
    user_home = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    spec = cli_spec(install_root, prefer_exe=prefer_exe)
    results: dict[str, str] = {}
    for client in clients:
        handler = _HANDLERS.get(client)
        if handler is None:
            continue
        try:
            updated = handler(spec, home=user_home, enabled=enabled, only_existing=only_existing)
            results[client] = ("configured" if enabled else "removed") if updated else "skipped"
        except (OSError, ValueError) as exc:
            results[client] = f"error:{exc}"
    return results


def migrate_client_configs(install_root: Path | str, *, home: Path | str | None = None, prefer_exe: bool = False) -> dict[str, str]:
    """Re-point every already-configured coding client to the new Memory installation."""
    return configure_clients(CLIENTS, install_root=install_root, home=home, enabled=True, only_existing=True, prefer_exe=prefer_exe)

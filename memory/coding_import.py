"""Local transcript readers for visible messages and embedded attachments."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from .archive import _codex_rows, _key, _timestamp
from .coding_hooks import (
    _activity_text, _agy_summary_lookup,
    _clean_meta_str as _safe_meta_str, _format_hook_tool_call as _format_tool_call,
    _same_workspace, _thinking_summary, _tool_name, _tool_result, _visible_part, safe,
)
from .exchange import workspace_root


def _embedded(parts):
    # Never resolve paths or fetch URLs found in a transcript.
    for i, part in enumerate(parts if isinstance(parts, list) else [], 1):
        if (not _visible_part(part)
                or part.get("type") not in ("image", "document", "input_image", "input_file", "file")):
            continue
        data = part.get("image_url") or part.get("url") or part.get("file_data")
        source = part.get("source")
        if isinstance(source, dict) and source.get("type") == "base64":
            data = f"data:{source.get('media_type')};base64,{source.get('data')}"
        if not isinstance(data, str) or not data.startswith("data:"):
            continue
        mime = data[5:80].split(";", 1)[0]
        ext = {"image/jpeg": "jpg", "text/plain": "txt"}.get(mime, mime.split("/")[-1])
        name = part.get("filename") or part.get("name") or f"attachment-{i}.{ext}"
        yield {"name": name, "data": data}


_AGY_STAMP = re.compile(r"^(?:Created At: [^\n]+\n)?(?:Completed At: [^\n]+\n)?")


class EmptyTranscriptError(ValueError):
    """Valid transcript file that contains no visible user, assistant, or activity entries yet."""


def _workspace_container_name(workspace_path):
    clean = _safe_meta_str(workspace_path, 512, allow_path=True)
    if not clean:
        return None
    norm = clean.replace("\\", "/").rstrip("/")
    if not norm:
        return None
    return (norm.rsplit("/", 1)[-1] if "/" in norm else norm)[:180]


def _finalize_conv_meta(platform, sid, *, workspace_path=None, branch=None, model=None,
                        container_id=None, parent_external_id=None, features=None,
                        extras=None, msg_meta=None):
    feats = set(features or ())
    ws_clean = _safe_meta_str(workspace_path, 512, allow_path=True)
    c_name = _workspace_container_name(ws_clean) if ws_clean else None
    c_type = "workspace" if ws_clean else None
    if ws_clean:
        feats.add("workspace")
    br = _safe_meta_str(branch, 160)
    if br:
        feats.add("branch")
    meta_dict = {k: v for k, v in (extras or {}).items() if v is not None and v != "" and v != []}
    result = {
        "raw_external_id": _safe_meta_str(str(sid), 160),
        "platform": platform,
        "container_id": _safe_meta_str(container_id, 160),
        "container_name": c_name,
        "container_type": c_type,
        "workspace_path": ws_clean,
        "branch": br,
        "model": _safe_meta_str(model, 120),
        "parent_external_id": _safe_meta_str(parent_external_id, 160),
        "features": sorted(feats) if feats else None,
        "meta": meta_dict or None,
    }
    if msg_meta:
        result["message_meta"] = msg_meta
    return {k: v for k, v in result.items() if v is not None}


def _activity_message(key, text, timestamp, *, meta_kind=None, meta_info=None):
    clean = _activity_text(text)
    if not clean or clean in ("OK", "ok", "{}"):
        return None
    if timestamp is not None:
        _timestamp(timestamp)
    msg = dict(id=str(key), role="tool", text=clean, timestamp=timestamp)
    if meta_kind or meta_info:
        msg["_meta"] = (meta_kind, meta_info)
    return msg


def _thinking_message(key, text, timestamp, *, meta_info=None):
    if not isinstance(text, str):
        return None
    clean = text.strip()
    if not clean:
        return None
    return _activity_message(key, f"[thinking] {clean}", timestamp, meta_kind="thinking", meta_info=meta_info)


def _message(key, role, text, timestamp, parts=None):
    files = list(_embedded(parts))
    if files and (text is None or isinstance(text, str) and not text.strip()):
        text = "[Attachment]"
    if role not in ("user", "assistant") or not safe(text):
        return
    if text.lstrip().startswith(("<environment_context>", "# AGENTS.md instructions",
                                 "<system-reminder>", "<local-command-", "<command-name>",
                                 "<turn_aborted>", "<permissions instructions>")):
        return
    if timestamp is not None:
        _timestamp(timestamp)
    result = dict(id=str(key), role=role, text=text, timestamp=timestamp)
    if files:
        result["originals"] = files
    return result


def _rows(path):
    with path.open("rb") as stream:
        for n, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Expected JSONL objects")
            yield n, row


def local_project(directory):
    if not isinstance(directory, str) or directory.startswith(("//", "\\\\")):
        raise ValueError("Expected local path")
    path = Path(directory)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("Missing project")
    return workspace_root(path.resolve(strict=True))


def _matches(directory, workspace):
    try:
        return local_project(directory) == workspace
    except (OSError, ValueError, RuntimeError):
        return False


def _opencode_directory(export, info):
    for container in (info, export):
        if not isinstance(container, dict):
            continue
        if "directory" in container:
            return True, container.get("directory")
        if "location" in container:
            loc = container.get("location")
            return True, loc.get("directory") if isinstance(loc, dict) else loc
        if "cwd" in container:
            return True, container.get("cwd")
        if "path" in container and isinstance(container.get("path"), dict):
            p = container["path"]
            if "cwd" in p or "root" in p:
                return True, p.get("cwd") if "cwd" in p else p.get("root")
    return False, None


def _record_tool_name(tool_names, name):
    clean = _tool_name(name)
    if clean and clean not in tool_names and len(tool_names) < 20:
        tool_names.append(clean)


def _codex(path, workspace, *, include_activity=False, include_meta=False):
    # A fork can embed its parent's metadata before the first response.
    # Keep physical line numbers so older import IDs remain stable.
    sessions = {}
    seen_activity = {}
    meta_by_sid = {}
    current = parent = None
    in_workspace = True
    stats = dict(unsupported_parts=0, weak_ids=0, pending_tail=False)

    def ensure_meta(sid):
        return meta_by_sid.setdefault(sid, dict(
            workspace_path=None, branch=None, model=None,
            parent_external_id=None, features=set(), extras={}, tool_names=[],
        ))

    def add_activity(sid, msg, line_no):
        if not msg:
            return
        ids = seen_activity.setdefault(sid, set())
        mid = msg["id"]
        if mid in ids:
            msg = dict(msg, id=f"{mid}-l{line_no}")
        ids.add(msg["id"])
        sessions[sid].append(msg)

    with path.open("rb") as stream:
        for n, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("type") == "session_meta":
                meta = row["payload"]
                sid = meta["id"]
                if not sid:
                    raise ValueError("Missing session ID")
                if workspace and not _matches(meta.get("cwd"), workspace):
                    current = parent = None
                    continue
                if current and sid == parent and not sessions[current]:
                    parent = None
                    continue
                current, parent = sid, meta.get("forked_from_id")
                in_workspace = True
                sessions.setdefault(current, [])
                if include_meta and isinstance(meta, dict):
                    st = ensure_meta(current)
                    cwd = _safe_meta_str(meta.get("cwd"), 512, allow_path=True)
                    if cwd:
                        st["workspace_path"] = cwd
                    git = meta.get("git")
                    if isinstance(git, dict):
                        st["branch"] = _safe_meta_str(git.get("branch"), 160) or st["branch"]
                        commit_hash = _safe_meta_str(git.get("commit_hash"), 80)
                        if commit_hash:
                            st["extras"]["commit_hash"] = commit_hash
                    forked = _safe_meta_str(meta.get("forked_from_id"), 160)
                    if forked:
                        st["parent_external_id"] = forked
                        st["extras"]["forked_from_id"] = forked
                        st["features"].add("fork")
                    for k_src, k_dst in (("originator", "originator"), ("cli_version", "cli_version"),
                                         ("model_provider", "model_provider"), ("source", "source_mode")):
                        val = _safe_meta_str(meta.get(k_src), 120)
                        if val:
                            st["extras"][k_dst] = val
                    m_val = _safe_meta_str(meta.get("model"), 120)
                    if m_val:
                        st["model"] = m_val
            elif current and row.get("type") == "turn_context":
                payload = row.get("payload")
                if workspace and isinstance(payload, dict) and "cwd" in payload:
                    in_workspace = _matches(payload["cwd"], workspace)
                if not in_workspace:
                    continue
                if include_meta and isinstance(row.get("payload"), dict):
                    st = ensure_meta(current)
                    m_val = _safe_meta_str(payload.get("model"), 120)
                    if m_val:
                        st["model"] = m_val
                    if not st["workspace_path"]:
                        cwd = _safe_meta_str(payload.get("cwd"), 512, allow_path=True)
                        if cwd:
                            st["workspace_path"] = cwd
            elif current and in_workspace and row.get("type") == "response_item":
                payload = row.get("payload") or {}
                if not _visible_part(payload):
                    continue
                ptype = payload.get("type")
                st = ensure_meta(current) if include_meta else None
                if ptype == "message":
                    if (payload.get("role") not in ("user", "assistant")
                            or payload.get("phase") not in (None, "commentary", "final_answer")):
                        continue
                    parts = payload.get("content") or []
                    if not isinstance(parts, list):
                        continue
                    visible = [p for p in parts if _visible_part(p)]
                    if len(visible) != len(parts):
                        payload["content"] = visible
                        line = json.dumps(row).encode()
                    if st is not None:
                        if payload.get("phase") == "commentary":
                            st["features"].add("commentary")
                        m_val = _safe_meta_str(payload.get("model"), 120)
                        if m_val:
                            st["model"] = m_val
                        parts = payload.get("content") or []
                        if isinstance(parts, list) and any(
                                isinstance(p, dict) and p.get("type") in ("input_image", "input_file")
                                for p in parts):
                            st["features"].add("attachments")
                    if include_activity and payload.get("phase") == "commentary" and payload.get("role") == "assistant":
                        texts = [p["text"] for p in visible
                                 if p.get("type") == "output_text" and isinstance(p.get("text"), str)]
                        body = "\n".join(t for t in texts if t.strip())
                        if body:
                            add_activity(current, _activity_message(
                                payload.get("id") or f"line-{n}", f"[commentary] {body}", row.get("timestamp"),
                                meta_kind="commentary"), n)
                        continue
                    media = {}
                    _, _, rows = _codex_rows([line], stats, session=current, start=n, media=media)
                    for key, _, role, text, ts, _, hidden in rows:
                        if not hidden:
                            msg = _message(key, role, text, ts, media.get(n))
                            if msg:
                                seen_activity.setdefault(current, set()).add(msg["id"])
                                sessions[current].append(msg)
                elif ptype == "reasoning":
                    if st is not None:
                        st["features"].add("thinking")
                    if include_activity:
                        # Only extract human-readable reasoning summaries; never store encrypted_content.
                        summary = _thinking_summary(payload)
                        if summary:
                            m_info = {"model": st["model"]} if st and st.get("model") else None
                            add_activity(current, _thinking_message(
                                payload.get("id") or f"line-{n}-think", summary,
                                row.get("timestamp"), meta_info=m_info), n)
                elif ptype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                    tname = payload.get("name") or payload.get("tool") or ptype
                    if st is not None:
                        st["features"].add("tool")
                        _record_tool_name(st["tool_names"], tname)
                    if include_activity and ptype in ("function_call", "custom_tool_call"):
                        text = _format_tool_call(tname, payload.get("arguments") or payload.get("input"))
                        if text:
                            clean_t = _tool_name(tname)
                            add_activity(current, _activity_message(
                                payload.get("call_id") or f"line-{n}", text, row.get("timestamp"),
                                meta_kind="tool_call", meta_info={"tool": clean_t} if clean_t else None), n)
                elif ptype in ("function_call_output", "custom_tool_call_output"):
                    if st is not None:
                        st["features"].add("tool")
                    if include_activity:
                        out = payload.get("output")
                        body = _tool_result(out)
                        if body:
                            call_id = _safe_meta_str(payload.get("call_id"), 64)
                            add_activity(current, _activity_message(
                                f"line-{n}-out", f"[tool_result] {body}", row.get("timestamp"),
                                meta_kind="tool_result", meta_info={"call_id": call_id} if call_id else None), n)
    for sid, items in sessions.items():
        if include_meta:
            st = ensure_meta(sid)
            extras = dict(st["extras"])
            if st["tool_names"]:
                extras["tool_names"] = st["tool_names"]
            yield sid, None, items, _finalize_conv_meta(
                "codex", sid,
                workspace_path=st["workspace_path"] or (str(workspace) if workspace else None),
                branch=st["branch"],
                model=st["model"],
                parent_external_id=st["parent_external_id"],
                features=st["features"],
                extras=extras,
            )
        else:
            yield sid, None, items


def _parts(parts):
    if not isinstance(parts, list):
        return ""
    return "\n".join(p["text"] for p in parts if _visible_part(p) and p.get("type") == "text"
                     and isinstance(p.get("text"), str))


def _claude(path, workspace, *, include_activity=False, include_meta=False):
    sessions = {}
    unscoped = {}
    meta_sessions = {}
    meta_unscoped = {}
    scoped = False

    def meta_bucket(target_meta, sid):
        return target_meta.setdefault(sid, dict(
            workspace_path=None, branch=None, model=None,
            parent_external_id=None, features=set(), extras={}, tool_names=[],
        ))

    for n, row in _rows(path):
        role = row.get("type")
        if row.get("isSidechain"):
            if include_meta and row.get("sessionId") and (not workspace or "cwd" not in row or _matches(row["cwd"], workspace)):
                target_m = meta_unscoped if workspace and "cwd" not in row else meta_sessions
                st = meta_bucket(target_m, row["sessionId"])
                st["features"].add("subagent")
                st["extras"]["has_sidechain"] = True
            continue
        if role not in ("user", "assistant") or not _visible_part(row) or row.get("isApiErrorMessage"):
            continue
        if not include_activity and row.get("toolUseResult") is not None:
            continue
        msg = row.get("message")
        if not _visible_part(msg) or msg.get("role") != role:
            continue
        if not row.get("sessionId"):
            raise ValueError("Missing Claude session")
        sid = row["sessionId"]
        scoped |= "cwd" in row
        if workspace and "cwd" in row and not _matches(row["cwd"], workspace):
            continue
        target = unscoped if workspace and "cwd" not in row else sessions
        messages = target.setdefault(sid, [])
        st = None
        if include_meta:
            target_m = meta_unscoped if workspace and "cwd" not in row else meta_sessions
            st = meta_bucket(target_m, sid)
            cwd = _safe_meta_str(row.get("cwd"), 512, allow_path=True)
            if cwd:
                st["workspace_path"] = cwd
            gb = _safe_meta_str(row.get("gitBranch"), 160)
            if gb:
                st["branch"] = gb
                st["extras"]["git_branch"] = gb
            slug = _safe_meta_str(row.get("slug"), 120)
            if slug:
                st["extras"]["slug"] = slug
            ver = _safe_meta_str(row.get("version"), 64)
            if ver:
                st["extras"]["cli_version"] = ver
            psid = _safe_meta_str(row.get("parentSessionId"), 160)
            if psid:
                st["parent_external_id"] = psid
                st["features"].add("subagent")
            rm = _safe_meta_str(msg.get("model"), 120)
            if rm:
                st["model"] = rm
        content = msg.get("content")
        base_id = row.get("uuid") or f"line-{n}"
        ts = row.get("timestamp")
        row_model = _safe_meta_str(msg.get("model"), 120)
        if st is not None and isinstance(content, list):
            for block in content:
                if not _visible_part(block):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    st["features"].add("thinking")
                elif btype == "tool_use":
                    st["features"].add("tool")
                    _record_tool_name(st["tool_names"], block.get("name"))
                elif btype == "tool_result":
                    st["features"].add("tool")
                elif btype in ("image", "document", "file"):
                    st["features"].add("attachments")
        if st is not None and row.get("toolUseResult") is not None:
            st["features"].add("tool")
        if row.get("toolUseResult") is None:
            if include_activity and role == "assistant" and isinstance(content, list):
                for idx, block in enumerate(content):
                    if _visible_part(block) and block.get("type") == "thinking":
                        thought = _thinking_summary(block) if "summary" in block else block.get("thinking")
                        if isinstance(thought, str) and thought.strip():
                            messages.append(_thinking_message(
                                f"{base_id}-th{idx}", thought, ts,
                                meta_info={"model": row_model} if row_model else None))
            text = content if isinstance(content, str) else _parts(content)
            messages.append(_message(base_id, role, text, ts, content))
        if include_activity and isinstance(content, list):
            for idx, block in enumerate(content):
                if not _visible_part(block):
                    continue
                btype = block.get("type")
                if btype == "tool_use" and role == "assistant":
                    bname = block.get("name")
                    summary = _format_tool_call(bname, block.get("input"))
                    if summary:
                        clean_b = _tool_name(bname)
                        messages.append(_activity_message(
                            block.get("id") or f"{base_id}-t{idx}", summary, ts,
                            meta_kind="tool_call", meta_info={"tool": clean_b} if clean_b else None))
                elif btype == "tool_result":
                    raw = block.get("content")
                    if raw is None:
                        raw = block.get("text")
                    body = _tool_result(raw)
                    if body:
                        messages.append(_activity_message(
                            f"{base_id}-r{idx}", f"[tool_result] {body}", ts,
                            meta_kind="tool_result"))
        elif include_activity and row.get("toolUseResult") is not None:
            body = _tool_result(row.get("toolUseResult"))
            if body:
                messages.append(_activity_message(
                    f"{base_id}-tr", f"[tool_result] {body}", ts, meta_kind="tool_result"))
    if not scoped and workspace:
        sessions = unscoped
        meta_sessions = meta_unscoped
    if len(sessions) > 1 and (not workspace or not scoped):
        raise ValueError("Select a project for mixed Claude logs")
    for sid, items in sessions.items():
        if include_meta:
            st = meta_sessions.get(sid, dict(
                workspace_path=None, branch=None, model=None,
                parent_external_id=None, features=set(), extras={}, tool_names=[],
            ))
            extras = dict(st["extras"])
            if st["tool_names"]:
                extras["tool_names"] = st["tool_names"]
            yield sid, None, items, _finalize_conv_meta(
                "claude", sid,
                workspace_path=st["workspace_path"] or (str(workspace) if workspace else None),
                branch=st["branch"],
                model=st["model"],
                parent_external_id=st["parent_external_id"],
                features=st["features"],
                extras=extras,
            )
        else:
            yield sid, None, items


def _agy(path, workspace=None, *, include_activity=False, include_meta=False):
    sid = None
    if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
        sid = path.parents[2].name
    messages, reply, fallback = [], None, None
    seen_ids = set()
    seen_steps = {}
    features = set()
    tool_names = []
    parent_id = None

    def emit(msg, line_no):
        if not msg:
            return
        mid = msg["id"]
        sig = (mid, msg["role"], msg["text"])
        if seen_steps.get(mid) == sig:
            return
        if mid in seen_ids:
            mid = f"{mid}-l{line_no}"
            msg = dict(msg, id=mid)
        seen_ids.add(mid)
        seen_steps[msg["id"]] = (msg["id"], msg["role"], msg["text"])
        messages.append(msg)

    for n, row in _rows(path):
        current = row.get("conversationId") or row.get("conversation_id")
        if current and sid and current != sid:
            raise ValueError("Mixed Antigravity sessions")
        sid = current or sid
        if row.get("status") != "DONE" or not _visible_part(row):
            continue
        if include_meta:
            pid = _safe_meta_str(row.get("parentConversationId") or row.get("parent_conversation_id")
                                 or row.get("rootConversationId"), 160)
            if pid and pid != sid:
                parent_id = parent_id or pid
                features.add("subagent")
            if row.get("attachments"):
                features.add("attachments")
        kind = row.get("type"), row.get("source")
        text = row.get("content")
        key = row.get("step_index", n)
        when = row.get("created_at")
        if kind == ("USER_INPUT", "USER_EXPLICIT") and isinstance(text, str):
            emit(reply, n)
            reply = None
            wrapped = re.match(r"\s*<USER_REQUEST>\r?\n?(.*?)\r?\n?</USER_REQUEST>", text, re.S)
            if wrapped:
                text = wrapped[1]
            elif text.lstrip().startswith("<USER_REQUEST>"):
                raise ValueError("Truncated Antigravity request")
            fallback = fallback or _key(path.stem, when, text)
            emit(_message(key, "user", text, when, row.get("attachments")), n)
        elif kind == ("PLANNER_RESPONSE", "MODEL"):
            thinking = _thinking_summary(row) if "summary" in row else row.get("thinking")
            tcalls = row.get("tool_calls")
            if include_meta:
                if isinstance(thinking, str) and thinking.strip():
                    features.add("thinking")
                if tcalls:
                    features.add("tool")
                    if isinstance(tcalls, list):
                        for tc in tcalls:
                            if _visible_part(tc):
                                _record_tool_name(tool_names, tc.get("name"))
            if include_activity and reply is not None:
                # Only the last planner response in a turn is a final answer.
                emit(_activity_message(reply["id"], f"[commentary] {reply['text']}", reply["timestamp"],
                                       meta_kind="commentary"), n)
                features.add("commentary")
                reply = None
            if tcalls:
                if include_activity:
                    if isinstance(thinking, str) and thinking.strip():
                        emit(_thinking_message(f"{key}-think", thinking, when), n)
                    lines = []
                    call_names = []
                    if isinstance(text, str) and text.strip():
                        lines.append(text.strip())
                    if isinstance(tcalls, list):
                        for tc in tcalls:
                            if _visible_part(tc):
                                cname = _tool_name(tc.get("name"))
                                if cname and cname not in call_names:
                                    call_names.append(cname)
                                formatted = _format_tool_call(tc.get("name"), tc.get("args") or tc.get("arguments"))
                                if formatted:
                                    lines.append(formatted)
                    if lines:
                        emit(_activity_message(
                            f"{key}-tc", "\n".join(lines), when,
                            meta_kind="tool_call", meta_info={"tools": call_names} if call_names else None), n)
            else:
                if include_activity and isinstance(thinking, str) and thinking.strip():
                    emit(_thinking_message(f"{key}-think", thinking, when), n)
                reply = _message(key, "assistant", text, when, row.get("attachments"))
        elif row.get("source") == "MODEL" and row.get("type") in (
                "GENERIC", "RUN_COMMAND", "VIEW_FILE", "EDIT_FILE", "SEARCH", "LIST_DIRECTORY"):
            if include_meta:
                features.add("tool")
            if include_activity and isinstance(text, str):
                cleaned = _tool_result(_AGY_STAMP.sub("", text))
                if cleaned and cleaned not in ("OK", "ok"):
                    rtype = row.get("type") or "STEP"
                    prefix = "[tool_result] " if rtype == "GENERIC" else f"[{rtype.lower()}] "
                    emit(_activity_message(
                        f"{key}-step", prefix + cleaned, when,
                        meta_kind="tool_result" if rtype == "GENERIC" else "tool_call",
                        meta_info={"step_type": _safe_meta_str(str(rtype), 48)}), n)
    emit(reply, 0)
    final_sid = sid or fallback
    summary = _agy_summary_lookup(path, final_sid)
    if workspace and (summary.get("invalid_workspace") or (
            summary.get("workspace_path") and not _same_workspace(summary["workspace_path"], workspace))):
        raise ValueError("Antigravity session belongs to another workspace")
    if not include_meta:
        return final_sid, None, messages
    if summary.get("parent_external_id"):
        parent_id = parent_id or summary["parent_external_id"]
        features.add("subagent")
    extras = {}
    if summary.get("summary_title"):
        extras["summary_title"] = summary["summary_title"]
    if parent_id:
        extras["parent_conversation_id"] = parent_id
    if tool_names:
        extras["tool_names"] = tool_names
    ws_path = (str(workspace_root(Path(workspace).resolve())) if workspace else None) or summary.get("workspace_path")
    conv_meta = _finalize_conv_meta(
        "antigravity", final_sid,
        workspace_path=ws_path,
        parent_external_id=parent_id,
        features=features,
        extras=extras,
    )
    return final_sid, summary.get("summary_title"), messages, conv_meta


def _opencode_activity_parts(key, parts, ts, *, model=None, features=None, tool_names=None):
    if not isinstance(parts, list):
        return [], []
    thoughts, tools = [], []
    for idx, p in enumerate(parts):
        if not _visible_part(p):
            continue
        ptype = p.get("type")
        if ptype == "reasoning":
            if features is not None:
                features.add("thinking")
            body = _thinking_summary(p) if "summary" in p else p.get("text")
            pt = (p.get("time") or {}).get("created") if isinstance(p.get("time"), dict) else None
            stamp = pt / 1000 if isinstance(pt, (int, float)) else ts
            msg = _thinking_message(f"{key}-oc{idx}", body, stamp,
                                    meta_info={"model": model} if model else None)
            if msg:
                thoughts.append(msg)
        elif ptype in ("tool", "tool-invocation", "tool_use", "tool-result", "tool_result"):
            if features is not None:
                features.add("tool")
            name = p.get("tool") or p.get("name") or ptype
            if tool_names is not None:
                _record_tool_name(tool_names, str(name))
            state = p.get("state") if isinstance(p.get("state"), dict) else {}
            kind = "tool_result" if "result" in str(ptype) else "tool_call"
            if not _visible_part(state):
                continue
            payload = state.get("input") or p.get("args") or p.get("input")
            output = _tool_result(state.get("output") or p.get("output") or p.get("result") or p.get("text"))
            if kind == "tool_result":
                summary = f"[tool_result] {output}" if output else ""
            else:
                summary = _format_tool_call(name, payload)
                if summary and output:
                    summary += "\n[tool_result] " + output
            clean_name = _tool_name(name)
            msg = _activity_message(f"{key}-oc{idx}", summary, ts,
                                    meta_kind=kind, meta_info={"tool": clean_name} if clean_name else None)
            if msg:
                tools.append(msg)
    return thoughts, tools


def _opencode_collect_meta(data, parts, state):
    m = data.get("model") if isinstance(data.get("model"), dict) else {}
    mid = _safe_meta_str(data.get("modelID") or m.get("modelID"), 120)
    if mid:
        state["model"] = mid
    pid = _safe_meta_str(data.get("providerID") or m.get("providerID"), 80)
    if pid:
        state["extras"]["provider_id"] = pid
    agent = _safe_meta_str(data.get("agent"), 80)
    if agent:
        state["extras"]["agent"] = agent
    mode = _safe_meta_str(data.get("mode"), 80)
    if mode:
        state["extras"]["mode"] = mode
    if isinstance(parts, list):
        for p in parts:
            if not _visible_part(p):
                continue
            ptype = p.get("type")
            if ptype == "reasoning":
                state["features"].add("thinking")
            elif ptype in ("tool", "tool-invocation", "tool_use", "tool-result", "tool_result"):
                if isinstance(p.get("state"), dict) and not _visible_part(p["state"]):
                    continue
                state["features"].add("tool")
                _record_tool_name(state["tool_names"], p.get("tool") or p.get("name") or ptype)
            elif ptype in ("image", "document", "file"):
                state["features"].add("attachments")


def _opencode_message(key, role, data, parts, *, include_activity=False, model=None):
    if role not in ("user", "assistant") or not _visible_part(data) or data.get("error") or data.get("summary"):
        return []
    ts = (data.get("time") or {}).get("created")
    stamp = ts / 1000 if isinstance(ts, (int, float)) else ts
    thoughts, tools = (_opencode_activity_parts(key, parts, stamp, model=model)
                       if include_activity and role == "assistant" else ([], []))
    if data.get("finish") == "tool-calls":
        return [*thoughts, *tools] if include_activity else []
    text = data.get("text") if role == "user" else None
    items = list(thoughts) if include_activity else []
    main = _message(key, role, text or _parts(parts), stamp, parts)
    if main:
        items.append(main)
    if include_activity:
        items.extend(tools)
    return items


def _opencode_json(path, workspace=None, *, include_activity=False, include_meta=False):
    export = json.loads(path.read_bytes())
    info = export.get("info") or export.get("session")
    if not info or info.get("parentID"):
        raise ValueError("Expected a main OpenCode session export")
    has_dir, directory = _opencode_directory(export, info)
    root = workspace_root(Path(workspace).expanduser().resolve()) if workspace else None
    if root and has_dir:
        if not _same_workspace(directory, root):
            raise ValueError("OpenCode session belongs to another workspace")
    messages = []
    state = dict(model=None, features=set(), extras={}, tool_names=[])
    if include_meta:
        proj_id = _safe_meta_str(info.get("projectID"), 160)
        if proj_id:
            state["extras"]["project_id"] = proj_id
        ver = _safe_meta_str(info.get("version"), 64)
        if ver:
            state["extras"]["oc_version"] = ver
    for row in export["messages"]:
        data = row.get("info", row)
        if data.get("sessionID", info["id"]) != info["id"]:
            raise ValueError("Mixed OpenCode sessions")
        has_path, msg_path = _opencode_directory(row, data)
        if root and has_path and not _same_workspace(msg_path, root):
            raise ValueError("OpenCode message belongs to another workspace")
        if (not _visible_part(row) or not _visible_part(data) or data.get("error") or data.get("summary")
                or data.get("role", data.get("type")) not in ("user", "assistant")):
            continue
        parts = row.get("parts", data.get("content"))
        if include_meta:
            _opencode_collect_meta(data, parts, state)
        messages.extend(_opencode_message(data["id"], data.get("role", data.get("type")), data,
                                          parts, include_activity=include_activity, model=state["model"]))
    if include_meta:
        extras = dict(state["extras"])
        if state["tool_names"]:
            extras["tool_names"] = state["tool_names"]
        ws_path = (directory if isinstance(directory, str) and directory else None) or (
            str(workspace_root(Path(workspace).expanduser().resolve())) if workspace else None)
        yield info["id"], info.get("title"), messages, _finalize_conv_meta(
            "opencode", info["id"],
            workspace_path=ws_path,
            container_id=info.get("projectID"),
            model=state["model"],
            parent_external_id=info.get("parentID"),
            features=state["features"],
            extras=extras,
        )
    else:
        yield info["id"], info.get("title"), messages


def _opencode_db(path, workspace, *, include_activity=False, include_meta=False):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"session_v2", "session_message", "session_part"} <= tables:
            table = "session_v2"
            messages = "SELECT id,type,data FROM session_message WHERE session_id=? ORDER BY seq"
            parts = ("SELECT data FROM session_part WHERE session_id=? AND message_id=? ORDER BY ordinal"
                     if include_activity or include_meta else
                     "SELECT data FROM session_part WHERE session_id=? AND message_id=? AND type IN ('text','file') ORDER BY ordinal")
        elif {"session", "message", "part"} <= tables:
            table = "session"
            messages = "SELECT id,NULL,data FROM message WHERE session_id=? ORDER BY time_created,id"
            parts = "SELECT data FROM part WHERE session_id=? AND message_id=? ORDER BY id"
        else:
            raise ValueError("Unsupported OpenCode schema")
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        field = "directory" if "directory" in columns else "location" if "location" in columns else "NULL"
        proj_col = "project_id" if "project_id" in columns else "NULL"
        ver_col = "version" if "version" in columns else "NULL"
        root = workspace_root(Path(workspace).expanduser().resolve()) if workspace else None
        sessions = f"SELECT id,title,{field},{proj_col},{ver_col} FROM {table} WHERE parent_id IS NULL"
        for sid, title, location, project_id, oc_version in db.execute(sessions):
            directory = (json.loads(location or "{}").get("directory")
                         if field == "location" else location if field != "NULL" else None)
            if root and not _same_workspace(directory, root):
                continue
            items = []
            state = dict(model=None, features=set(), extras={}, tool_names=[])
            if include_meta:
                pid = _safe_meta_str(project_id, 160)
                if pid:
                    state["extras"]["project_id"] = pid
                ver = _safe_meta_str(oc_version, 64)
                if ver:
                    state["extras"]["oc_version"] = ver
                if db.execute(f"SELECT 1 FROM {table} WHERE parent_id=? LIMIT 1", (sid,)).fetchone():
                    state["features"].add("subagent")
            for mid, role, raw in db.execute(messages, (sid,)):
                data = json.loads(raw)
                role = role or data.get("role")
                if (role not in ("user", "assistant") or not _visible_part(data) or data.get("error")
                        or data.get("summary") or data.get("sessionID", sid) != sid):
                    continue
                has_path, msg_path = _opencode_directory({}, data)
                if root and has_path and not _same_workspace(msg_path, root):
                    continue
                blocks = [json.loads(r[0]) for r in db.execute(parts, (sid, mid))]
                msg_parts = blocks or data.get("content")
                if include_meta:
                    _opencode_collect_meta(data, msg_parts, state)
                items.extend(_opencode_message(mid, role, data, msg_parts,
                                               include_activity=include_activity, model=state["model"]))
            if include_meta:
                extras = dict(state["extras"])
                if state["tool_names"]:
                    extras["tool_names"] = state["tool_names"]
                ws_path = (directory if isinstance(directory, str) and directory else None) or (
                    str(root) if root else None)
                yield sid, title, items, _finalize_conv_meta(
                    "opencode", sid,
                    workspace_path=ws_path,
                    container_id=project_id,
                    model=state["model"],
                    features=state["features"],
                    extras=extras,
                )
            else:
                yield sid, title, items


def conversations_with_meta(platform, path, workspace=None, *, include_activity=False):
    """Yield (sid, title, messages, conv_meta) preserving coding structural & message metadata."""
    path = Path(path)
    if platform == "opencode":
        rows = (_opencode_json(path, workspace, include_activity=include_activity, include_meta=True)
                if path.suffix.lower() == ".json"
                else _opencode_db(path, workspace, include_activity=include_activity, include_meta=True))
    elif platform in ("codex", "claude"):
        root = workspace_root(Path(workspace).resolve()) if workspace else None
        rows = (_codex if platform == "codex" else _claude)(
            path, root, include_activity=include_activity, include_meta=True)
    elif platform == "antigravity":
        ws_root = workspace_root(Path(workspace).resolve()) if workspace else None
        sid, title, messages, conv_meta = _agy(
            path, workspace=ws_root, include_activity=include_activity, include_meta=True)
        rows = [(sid, title, messages, conv_meta)]
    else:
        raise ValueError("Unsupported coding platform")
    found = False
    for sid, title, items, conv_meta in rows:
        clean = []
        msg_meta = []
        for item in items:
            if not item:
                continue
            step_meta = item.pop("_meta", None)
            clean.append(item)
            if step_meta and (step_meta[0] or step_meta[1]):
                msg_meta.append((item["id"], step_meta[0], step_meta[1]))
        if not isinstance(sid, str) or not sid or not clean:
            continue
        if len(set(m["id"] for m in clean)) != len(clean):
            raise ValueError("Duplicate transcript message ID")
        found = True
        meta_out = dict(conv_meta)
        if workspace:
            # Only the caller's authorized local root may be inspected, never a path
            # copied out of a transcript. Avoid attaching a different subdirectory.
            root = workspace_root(Path(workspace).expanduser().resolve())
            ws_path = _safe_meta_str(str(root), 512, allow_path=True)
            if ws_path:
                meta_out.update(workspace_path=ws_path, container_name=_workspace_container_name(ws_path),
                                container_type="workspace")
            # The checkout today says nothing about the branch of an old transcript.
        if msg_meta:
            meta_out["message_meta"] = msg_meta
        label = _safe_meta_str(title, 160) or f"{platform} {_safe_meta_str(sid, 12) or _key(sid)[:12]}"
        yield sid, label, clean, meta_out
    if not found:
        raise EmptyTranscriptError("No visible coding messages")


def conversations(platform, path, workspace=None, *, include_activity=False):
    """Yield stable session IDs, display titles and ordered messages (plus local tool activity when enabled)."""
    for sid, title, clean, _ in conversations_with_meta(
            platform, path, workspace=workspace, include_activity=include_activity):
        yield sid, title, clean

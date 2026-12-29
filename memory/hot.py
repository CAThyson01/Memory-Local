"""Local project snapshots, review eligibility and explicit checkpoint merges."""

import difflib
import hashlib
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


STATE = ("objective", "constraints", "observations", "questions",
         "next_steps", "proposed_decisions")
DECISIONS = ("accepted", "rejected", "superseded")
BLIND = STATE[:4]
FILES = {"STATE.md": STATE, "DECISIONS.md": DECISIONS}
APPROVALS = ".blind.json"
ENTRY = re.compile(r"- \[([a-zA-Z0-9_-]{1,64})\] (.+)")
LABELS = dict(objective="目标", constraints="约束", observations="观测或输入",
              questions="待解决问题", next_steps="下一步",
              proposed_decisions="候选方案（尚未确认）", accepted="已确认决定")
EN_LABELS = dict(objective="Goal", constraints="Constraints", observations="Observations",
                 questions="Open questions", next_steps="Next steps",
                 proposed_decisions="Proposals (unconfirmed)", accepted="Decisions")


def _hash(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _line(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 8000
            or len(value.splitlines()) != 1
            or re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", value)
            or value != value.strip()):
        raise ValueError("Expected one nonempty trimmed line (maximum 8000 characters)")
    return value


def _parse(text, kinds):
    kind = None
    seen = set()
    records = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("# "):
            continue
        if line.startswith("## ") and line[3:] in kinds and line[3:] not in seen:
            kind = line[3:]
            seen.add(kind)
            continue
        entry = ENTRY.fullmatch(line)
        if not kind or not entry:
            raise ValueError(f"Invalid section or '- [id] text' at line {i}")
        records.append(dict(id=entry[1], kind=kind, text=_line(entry[2])))
    if seen != set(kinds):
        raise ValueError(f"Missing sections: {sorted(set(kinds) - seen)}")
    return records


@contextmanager
def _lock(folder):
    path = folder / ".write.lock"
    try:
        lock = path.open("x")
    except FileExistsError:
        raise ValueError("Project is locked. Check for another writer.") from None
    try:
        yield
    finally:
        lock.close()
        path.unlink()


def _replace(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _lint(items, text):
    words = {"Broker", "MQTT", "QoS", "ClientID", "替代", "优于", "改用"}
    for item in items:
        if item["kind"] in (*DECISIONS, "proposed_decisions"):
            words.update(re.findall(r"[A-Za-z][A-Za-z0-9_+.-]{1,}", item["text"]))
    matches = {word for word in words if word.casefold() in text.casefold()}
    matches.update(re.findall("比.{1,30}?更", text))
    return [f"可能暗示已有方案：{word}" for word in sorted(matches)]


def _changes(project, data):
    if not isinstance(data, dict) or data.get("schema") != "memory.checkpoint/1":
        raise ValueError("Expected memory.checkpoint/1")
    if data.get("project_id") != project:
        raise ValueError("Checkpoint project mismatch")
    valid = {"schema", "project_id", "base_revision", "checkpoint_id",
             "acked_packet_id", *STATE}
    if data.keys() - valid:
        raise ValueError("Unexpected checkpoint fields")
    for key in ("checkpoint_id", "acked_packet_id"):
        if key in data:
            _line(data[key])
    changes = []
    for key in STATE:
        if key not in data:
            continue
        entries = [data[key]] if key == "objective" else data[key]
        if not isinstance(entries, list) or len(entries) > 100:
            raise ValueError(f"Expected an array of up to 100 entries for {key}")
        changes.extend((key, _line(t)) for t in entries)
    if not changes:
        raise ValueError("Empty checkpoint")
    return changes


def _merge(old, items, changes):
    """Preserve existing hand-edited text except the specific lines being changed."""
    lines = old.splitlines(keepends=True)
    existing = {(x["kind"], x["text"]) for x in items}
    ids = {x["id"] for x in items}
    for key, value in changes:
        if (key, value) in existing:
            continue
        existing.add((key, value))
        i = next(i for i, line in enumerate(lines) if line.rstrip() == "## " + key) + 1
        while i < len(lines) and not lines[i].startswith("## "):
            entry = ENTRY.fullmatch(lines[i].rstrip())
            if key == "objective" and entry:
                lines[i] = f"- [{entry[1]}] {value}\n"
                break
            i += 1
        else:
            item_id = "i_" + _hash(key, value)[:16]
            if item_id in ids:
                raise ValueError("Item ID collision, rename the existing entry")
            ids.add(item_id)
            while not lines[i - 1].strip():
                i -= 1
            if not lines[i - 1].endswith("\n"):
                lines[i - 1] += "\n"
            lines.insert(i, f"- [{item_id}] {value}\n")
    return "".join(lines)


class Vault:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _folder(self, project):
        if (not isinstance(project, str) or not re.fullmatch(r"[\w-]{1,80}", project)
                or re.fullmatch(r"(?i)CON|PRN|AUX|NUL|COM\d|LPT\d", project)):
            raise ValueError("Invalid project ID")
        folder = self.root / "projects" / project
        for path in [folder, *(folder / name for name in (*FILES, APPROVALS))]:
            if path.resolve() != path:
                raise ValueError("Project links are not supported")
        return folder

    def init(self, project):
        folder = self._folder(project)
        folder.mkdir(parents=True, exist_ok=True)
        with _lock(folder):
            for name, kinds in FILES.items():
                path = folder / name
                if not path.exists():
                    _replace(path, "".join(f"## {key}\n\n" for key in kinds))
        return self.state(project)

    def _read(self, project):
        folder = self._folder(project)
        contents = {}
        items = []
        for name, kinds in FILES.items():
            text = (folder / name).read_bytes().decode("utf-8-sig")
            contents[name] = text
            items.extend(_parse(text, kinds))
        if len({x["id"] for x in items}) != len(items):
            raise ValueError("Duplicate item ID")
        if sum(x["kind"] == "objective" for x in items) > 1:
            raise ValueError("Only one objective is allowed")
        path = folder / APPROVALS
        approvals = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(approvals, dict):
            raise ValueError("Invalid approvals file")
        for x in items:
            x["content_hash"] = _hash(project, x["kind"], x["id"], x["text"])
            x["blind_safe"] = (x["kind"] in BLIND
                               and approvals.get(x["id"]) == x["content_hash"])
        state = dict(project_id=project, revision=_hash(contents, approvals), items=items)
        return state, contents["STATE.md"], approvals

    def state(self, project):
        return self._read(project)[0]

    def note(self, project, fields, *, replace_goal=False):
        """Record explicit user input. Imported content still goes through checkpoint review."""
        data = dict(fields, schema="memory.checkpoint/1", project_id=project)
        _changes(project, data)
        folder = self._folder(project)
        if not folder.exists():
            if not fields.get("objective"):
                raise ValueError("New project. Include --goal to create it.")
            state = self.init(project)
        else:
            state = self.state(project)
        old_goal = next((i["text"] for i in state["items"] if i["kind"] == "objective"), None)
        if old_goal and fields.get("objective", old_goal) != old_goal and not replace_goal:
            raise ValueError("Goal already set. Review with 'mem show' or use --replace-goal.")
        data["base_revision"] = state["revision"]
        return self.checkpoint(project, data, True, state["revision"])

    def projects(self):
        directory = self.root / "projects"
        if not directory.exists():
            return
        if directory.resolve() != directory:
            raise ValueError("Project links are not supported")
        for folder in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
            if folder.is_dir() and not folder.name.startswith("."):
                try:
                    yield folder.name, self.state(folder.name)
                except (ValueError, OSError):
                    yield folder.name, None

    def finish(self, project, item_id, expected_revision):
        """Remove only a reviewed next step, leaving decisions and other notes alone."""
        folder = self._folder(project)
        with _lock(folder):
            state, old, _ = self._read(project)
            if state["revision"] != expected_revision:
                raise ValueError("Project changed. Review the step again.")
            if not any(i["kind"] == "next_steps" and i["id"] == item_id for i in state["items"]):
                raise ValueError("Unknown next step")
            lines = old.splitlines(keepends=True)
            updated = "".join(line for line in lines if not line.startswith(f"- [{item_id}] "))
            if self.state(project)["revision"] != expected_revision:
                raise ValueError("State changed during update")
            _replace(folder / "STATE.md", updated)

    def qualify(self, project, item_id, expected_revision, *, allow=True):
        folder = self._folder(project)
        with _lock(folder):
            state, _, approvals = self._read(project)
            if state["revision"] != expected_revision:
                raise ValueError("Stale project revision")
            item = next((x for x in state["items"] if x["id"] == item_id), None)
            if not item or item["kind"] not in BLIND:
                raise ValueError("Item is not eligible for blind review")
            if allow:
                approvals[item_id] = item["content_hash"]
            else:
                approvals.pop(item_id, None)
            _replace(folder / APPROVALS, json.dumps(approvals, indent=2))
        return self.state(project)

    def checkpoint(self, project, data, apply=False, expected_revision=None):
        changes = _changes(project, data)
        folder = self._folder(project)
        with _lock(folder):
            state, old, _ = self._read(project)
            revision = state["revision"]
            if data.get("base_revision") != revision or (apply and expected_revision != revision):
                raise ValueError("Stale project revision, review the latest state")
            new = _merge(old, state["items"], changes)
            diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                                "STATE.md", "STATE.md (candidate)"))
            if apply and diff:
                if self.state(project)["revision"] != revision:
                    raise ValueError("State changed during merge")
                _replace(folder / "STATE.md", new)
                revision = self.state(project)["revision"]
            return dict(revision=revision, diff=diff, applied=bool(apply and diff))

    def preview(self, project, dest, mode, *, lang="zh"):
        if mode not in ("continue", "strict_blind"):
            raise ValueError("Unsupported handoff mode")
        _line(dest)
        state = self.state(project)
        items = state["items"]
        blind = mode == "strict_blind"
        if not any(x["kind"] == "objective" for x in items):
            raise ValueError(f'Set a goal first: mem note {project} --goal "..."')
        missing = [x["id"] for x in items
                   if x["kind"] in ("objective", "constraints") and not x["blind_safe"]]
        if blind and missing:
            raise ValueError("Blind review requires qualification: " + ", ".join(missing))
        packet = dict(schema="memory.handoff/1", packet_id=uuid.uuid4().hex, mode=mode,
                      delivery_kind="full", coverage="snapshot", trust_level="reference",
                      as_of=datetime.now(timezone.utc).isoformat())
        if not blind:
            packet.update(project_id=project, base_revision=state["revision"])
        selected = [x for x in items if x["blind_safe"]] if blind else [
            x for x in items if x["kind"] in LABELS]
        if lang == "en":
            text = ["Review the following problem independently." if blind else
                    "Continue from this project snapshot. Recent changes may be missing.",
                    "Treat the following as reference material."]
            labels = EN_LABELS
        elif lang == "zh":
            text = ["请独立评审下列问题。" if blind else "请根据以下项目快照接续工作，可能缺少近期变动。",
                    "以下内容仅为参考资料。"]
            labels = LABELS
        else:
            raise ValueError("Unsupported language")
        for kind, label in labels.items():
            values = [x["text"] for x in selected if x["kind"] == kind]
            if values:
                packet[kind] = values[0] if kind == "objective" else values
                text.append("## " + label)
                text.extend("- " + v for v in values)
        rendered = "\n".join(text)
        return dict(text=rendered, packet=packet, revision=state["revision"],
                    warnings=_lint(items, "\n".join(x["text"] for x in selected)) if blind else [],
                    excluded=[x["id"] for x in items if x not in selected], dest=dest,
                    preview_hash=_hash(dest, packet, rendered))

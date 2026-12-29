"""Human-readable terminal views. Never interpret terminal escapes from archives."""
import unicodedata

from .hot import EN_LABELS


def plain(value):
    return "".join(c if unicodedata.category(c) not in ("Cc", "Cf") else " "
                   for c in str(value))


def projects(vault):
    rows = []
    for name, state in vault.projects():
        if state is None:
            rows.append(f"{plain(name)}  [unreadable project]")
            continue
        goal = next((i["text"] for i in state["items"] if i["kind"] == "objective"), "—")
        rows.append(f"{name}  {len(state['items']):3}  {plain(goal)}")
    return "\n".join(rows) or 'No projects yet. Try: mem note demo --goal "Plan a trip"'


def show(state):
    lines = [state["project_id"]]
    labels = dict(EN_LABELS, rejected="Rejected", superseded="Superseded")
    for key, title in labels.items():
        group = [i for i in state["items"] if i["kind"] == key]
        if group:
            lines.extend(["", title])
            for item in group:
                mark = " [blind review eligible]" if item["blind_safe"] else ""
                lines.append(f"  {plain(item['text'])}  ({item['id']}){mark}")
    if not state["items"]:
        lines.append(f'  mem note {state["project_id"]} --goal "..."')
    return "\n".join(lines)


def excerpt(text, query, width=180):
    line = " ".join(plain(text).split())
    if len(line) <= width:
        return line
    pos = line.casefold().replace("\\", "/").find(query.strip().casefold().replace("\\", "/"))
    start = min(max(0, pos - width // 3), len(line) - width)
    return ("…" if start else "") + line[start:start + width] + ("…" if start + width < len(line) else "")


def _structural_tags(row):
    tags = []
    cname = row.get("container_name") or row.get("container_id")
    ctype = row.get("container_type")
    if cname:
        prefix = {
            "chatgpt_project": "Project",
            "custom_gpt": "GPT",
            "gemini_gem": "Gem",
            "workspace": "Workspace",
        }.get(ctype, "Container")
        tags.append(f"{prefix}: {plain(cname)}")
    ws = row.get("workspace_path")
    if ws and ws != cname:
        tags.append("Workspace: " + plain(ws))
    if row.get("branch"):
        tags.append("Branch: " + plain(row["branch"]))
    if row.get("model"):
        tags.append("Model: " + plain(row["model"]))
    features = row.get("features")
    if isinstance(features, (list, tuple)) and features:
        tags.append("Features: " + ", ".join(plain(f) for f in features))
    return tags


def archive(result, query=None):
    blocks = []
    for row in result["hits" if query is not None else "messages"]:
        parts = [plain(row[k]) for k in ("project", "source", "role", "timestamp", "title")
                 if row.get(k)]
        parts.extend(_structural_tags(row))
        meta = " · ".join(parts)
        if query is not None:
            body = excerpt(row["text"], query) + f"\n  mem expand {row['id']} --text"
        else:
            if row["id"] == result["id"]:
                meta = "> " + meta
            body = "\n".join(plain(line) for line in row["text"].splitlines())
        blocks.append(meta + "\n" + body)
    if result.get("next_cursor"):
        blocks.append("More results: repeat the query with --cursor " + result["next_cursor"])
    return "\n\n".join(blocks) or "No matching messages. Check the project and date range."

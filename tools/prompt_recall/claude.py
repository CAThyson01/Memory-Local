"""Experimental UserPromptSubmit reader. Never installs itself or contacts a model."""
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.prompt_recall.common import recall_context


def render(event, policy):
    context = recall_context(event, policy, "claude-code", "UserPromptSubmit")
    if not context:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}


def main():
    try:
        data = sys.stdin.buffer.read(65537)
        output = render(json.loads(data), Path(sys.argv[1])) if len(data) <= 65536 else {}
    except Exception:
        # A missing, locked or expired source must not interrupt a normal prompt.
        output = {}
    print(json.dumps(output))


if __name__ == "__main__":
    main()

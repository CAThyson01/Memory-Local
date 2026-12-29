"""Create a short-lived read permit for one local CLI session. No hook installation."""
import argparse
import json
from pathlib import Path
import subprocess
import time

from memory.shared import _identifier
from tools.session_start.startup import identity


def prepare(output, *, home, checkout, destination, session, sources, project="personal",
            binding=None, minutes=60, expanded=False, follow_up=False):
    checkout = checkout.resolve(strict=True)
    database = (home.expanduser() / "personal.db").resolve(strict=True)
    output = output.expanduser().absolute()
    if output.resolve() != output or output.is_relative_to(checkout) or database.is_relative_to(checkout):
        raise ValueError("Use a private database and permit outside the checkout")
    if not database.is_file() or not 1 <= minutes <= 1440:
        raise ValueError("Expected a local archive and a lifetime of 1 to 1440 minutes")
    if not isinstance(sources, list) or not sources or any(
            not isinstance(s, str) or not s.strip() or (s.startswith("profile:") and s != "profile:" + project)
            for s in sources):
        raise ValueError("Specify sources and use only the current collection's profile")
    permit = dict(destination=destination, mode="normal", project=_identifier(project),
                  session_id=_identifier(session), checkout=identity(checkout),
                  database=str(database), sources=list(dict.fromkeys(sources)),
                  expires=int(time.time()) + 60*minutes,
                  expanded_context=expanded or follow_up, include_follow_up=follow_up)
    if destination == "gemini-cli":
        permit["binding"] = _identifier(binding)
    elif destination != "claude-code" or binding is not None:
        raise ValueError("Only Gemini CLI requires a binding")
    raw = json.dumps(permit, ensure_ascii=False, indent=2).encode()
    if len(raw) > 8192:
        raise ValueError("Permit exceeds 8 KiB")
    with output.open("xb") as stream:
        stream.write(raw)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--destination", choices=["gemini-cli", "claude-code"], required=True)
    parser.add_argument("--binding")
    parser.add_argument("--session", required=True)
    parser.add_argument("--project", default="personal")
    parser.add_argument("--read-source", dest="sources", action="append", required=True)
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--expanded", action="store_true")
    parser.add_argument("--follow-up", action="store_true", help="Include surrounding and follow-up turns")
    try:
        print(prepare(**vars(parser.parse_args())))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))

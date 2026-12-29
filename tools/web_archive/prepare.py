"""Generate local Chrome host files for an isolated Windows lab. Never registers a host."""
import argparse
from getpass import getpass
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import time

from memory.archive import Archive
from memory.shared import _identifier
from tools.web_archive.host import approved_urls, destination, profile_destinations, route


def launcher_bytes(permit, *, desktop=False):
    if getattr(sys, "frozen", False):
        return (b'@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
                b'"%~dp0..\\app\\Memory.exe" %*\r\n')
    host = Path(__file__).resolve().with_name("host.py")
    if desktop:
        host = permit.parent.parent / "app/tools/web_archive/host.py"
    python = Path(sys.executable).resolve()
    # Reject batch-expansion or quote characters in every path.
    for p in (python, host, permit):
        if any(c in str(p) for c in '%"\r\n'):
            raise ValueError("Paths cannot contain percent signs, quotes or line breaks")
    if all(str(p).isascii() for p in (python, host, permit)):
        return (f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
                f'"{python}" -X utf8 -I -B "{host}" "{permit}" %*\r\n').encode("ascii")
    return (f'@echo off\r\nchcp 65001 >nul\r\nsetlocal DisableDelayedExpansion\r\n'
            f'"{python}" -X utf8 -I -B "{host}" "{permit}" %*\r\n').encode("utf-8")


def prepare(folder, extension, account, project, url=None, minutes=None, require_export=False,
            recall_to=None, models=None, auto_recall=False, continuous=False, gemini_email=None,
            profile_to=None, auto_profile=False, manage=False):
    if not re.fullmatch("[a-p]{32}", extension):
        raise ValueError("Expected Chrome extension ID")
    origin = f"chrome-extension://{extension}/"
    folder = folder.expanduser().resolve()
    launcher = folder / "launch.cmd"
    permit = folder / "permit.json"
    manifest = folder / "org.memory.archive.json"
    wrapper = launcher_bytes(permit)
    policy = dict(mode="web-archive", account=_identifier(account), project=_identifier(project),
                  origin=origin, database=str(folder / "personal.db"))
    if continuous:
        if (continuous is not True or url is not None or minutes is not None
                or recall_to is not None or auto_recall or require_export):
            raise ValueError("Continuous mode cannot be combined with exact-page grant options")
        policy["continuous"] = True
    else:
        minutes = 15 if minutes is None else minutes
        if url is None or not 1 <= minutes <= 60:
            raise ValueError("Expected conversation URL and 1 to 60 minutes")
        urls = approved_urls({"urls": url} if isinstance(url, list) else {"url": url})
        policy.update(urls=urls, expires=int(time.time())+minutes*60)
    if gemini_email is not None:
        email = gemini_email.strip().lower()
        if not continuous or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", email):
            raise ValueError("Expected a Gemini email address and continuous mode")
        policy["gemini_digest"] = sha256(email.encode()).hexdigest()
    if auto_profile:
        if not continuous or not gemini_email:
            raise ValueError("Automatic profile updates require continuous mode and a Gemini binding")
        policy["auto_profile"] = True
    if manage:
        if not continuous:
            raise ValueError("The local manager requires continuous mode")
        policy["manage"] = True
        policy["require_binding"] = ["chatgpt", "gemini"]
    if profile_to is not None:
        policy["profile_to"] = profile_to
        profile_destinations(policy)
    if recall_to:
        for target in recall_to:
            provider = destination(target)
            if not any(route(u)[0] != provider for u in urls):
                raise ValueError("Missing opposite platform archive URL")
        policy["recall_to"] = recall_to
    if auto_recall:
        if not recall_to:
            raise ValueError("Automatic recall requires a recall destination")
        policy["auto_recall"] = True
    if models:
        if not (continuous or recall_to):
            raise ValueError("Models require a recall destination")
        root = models.expanduser().resolve(strict=True)
        for name in ("embedding/encoder.onnx", "relevance/reranker.onnx"):
            (root / name).resolve(strict=True)
        policy["models"] = str(root)
    if require_export:
        if any(not u.startswith("https://chatgpt.com/") for u in urls):
            raise ValueError("Export verification requires ChatGPT URLs only")
        policy["require_export"] = True
    raw = json.dumps(policy, indent=2)
    if len(raw.encode("utf8")) > 8192:
        raise ValueError("Permit exceeds 8 KiB")
    folder.mkdir(parents=True, exist_ok=False)
    Archive(folder / "personal.db")
    launcher.write_bytes(wrapper)
    manifest.write_text(json.dumps(dict(name="org.memory.archive", description="Local archive lab",
        path=str(launcher), type="stdio", allowed_origins=[origin]), indent=2), encoding="utf8")
    permit.write_bytes(raw.encode("utf8"))
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    grant = parser.add_mutually_exclusive_group(required=True)
    grant.add_argument("--url", action="append")
    grant.add_argument("--continuous", action="store_true",
                       help="Archive and recall until revoked. Use --manage for account binding")
    parser.add_argument("--recall-to", action="append",
                        help="Allow this exact destination to receive the opposite web source")
    parser.add_argument("--auto-recall", action="store_true",
                        help="Allow automatic draft recall on the specified --recall-to pages")
    parser.add_argument("--models", type=Path, help="Trusted local ONNX pair for draft recall")
    for name in ("extension", "account", "project"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--minutes", type=int, help="Exact-page grant lifetime (default 15)")
    parser.add_argument("--require-export", action="store_true",
                        help="Require every ChatGPT snapshot to match an imported branch prefix")
    parser.add_argument("--bind-gemini", action="store_true",
                        help="Prompt for a Gemini email to restrict continuous mode")
    parser.add_argument("--profile-to", action="append", choices=("chatgpt", "gemini"),
                        help="Allow this site to receive matching project profile entries in continuous mode")
    parser.add_argument("--auto-profile", action="store_true",
                        help="Maintain local preferences from explicit user statements (bound mode only)")
    parser.add_argument("--manage", action="store_true",
                        help="Manage this project's local memories and require binding before web capture")
    options = vars(parser.parse_args())
    if options.pop("bind_gemini"):
        if not options["continuous"]:
            parser.error("--bind-gemini requires --continuous")
        options["gemini_email"] = getpass("Gemini email: ")
    print(prepare(**options))

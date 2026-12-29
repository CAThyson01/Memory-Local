"""Run the installed Codex CLI with synthetic history and a loopback Responses stub."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from memory.archive import Archive
from tests.test_archive import chat


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses" or self.headers.get("Authorization"):
            self.send_error(400)
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data["input"])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        message = dict(type="message", id="msg_demo", role="assistant", status="completed",
                       content=[dict(type="output_text", text="fixture-ok", annotations=[])])
        for event in [
            dict(type="response.created", response=dict(id="resp_demo", status="in_progress")),
            dict(type="response.output_item.done", output_index=0, item=message),
            dict(type="response.completed", response=dict(id="resp_demo", status="completed",
                                                          output=[message])),
        ]:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())


def check(root, server, models):
    repo = root / "demo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    home = root / "codex"
    home.mkdir()
    (home / "config.toml").write_text(f"""
model = "fixture"
model_provider = "fixture"
check_for_update_on_startup = false
[analytics]
enabled = false
[model_providers.fixture]
name = "Memory offline fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""", encoding="utf-8")
    db = Archive(root / "personal.db")
    export = root / "fixture.json"
    for binding, marker in [("demo", "恒温箱"), ("other", "FORBIDDEN_FIXTURE")]:
        export.write_text(json.dumps([chat([
            "让神经元有自己的时钟，即便没有输入，内部状态也一直在变。反例是" + marker + "。",
            "先假设变化是线性的。", "更正：只是假设，尚未验证。", "收到。"
        ])]), encoding="utf-8")
        db.import_file(export, "personal", binding=binding)
    db.set_profile("personal", "偏好", "保留反例", ["神经元", "观测"])
    prompt = ("两次观测相隔很久时，网络怎样保留这段空白期里的变化？"
              if models else "神经元有自己的时钟是什么意思？")
    # Use only a disposable CLI home and a fixed local backend. Do not inherit credentials.
    keep = {"PATH", "SYSTEMROOT", "TEMP", "TMP", "PATHEXT", "COMSPEC", "WINDIR", "PYTHONPATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    # On Windows the HTTP client can still pick up the system proxy without
    # inheriting proxy variables. Keep the synthetic loopback request local.
    env.update(CODEX_HOME=str(home), HOME=str(root), USERPROFILE=str(root),
               NO_PROXY="127.0.0.1,localhost,::1",
               PYTHONPATH=os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[2]),
                                                      env.get("PYTHONPATH")])))
    command = [sys.executable, "-B", "-m", "tools.prompt_recall.codex", "--run", "--home",
               str(root), "--read-source", "chatgpt:demo", "--read-source", "profile:personal",
               "--follow-up"]
    if models:
        command += ["--embedding-model", str(models / "embedding/encoder.onnx"), "--min-similarity",
                    "0.50", "--reranker", str(models / "relevance/reranker.onnx"), "--min-relevance", "-4.3"]
    result = subprocess.run(command, input=prompt.encode(), capture_output=True, env=env, cwd=repo,
                            timeout=60)
    if result.returncode or len(server.requests) != 1 or b"fixture-ok" not in result.stdout:
        raise RuntimeError(f"CLI exit {result.returncode}, local requests {len(server.requests)}: "
                           + result.stderr.decode("utf-8", "replace")[-1200:])
    items = server.requests[0]
    user = json.dumps([item for item in items if item.get("role") == "user"], ensure_ascii=False)
    for name, marker in zip(("prompt", "counterexample", "correction", "profile", "context"),
                            (prompt, "恒温箱", "尚未验证", "保留反例", "CTX_INJECT")):
        if marker not in user:
            raise AssertionError(f"Missing {name} in first user input")
    if "FORBIDDEN_FIXTURE" in json.dumps(items):
        raise AssertionError("Unselected account in request")
    print("First Codex CLI request contained the authorized example, correction and profile.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, help="Optional local ONNX pair directory")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Stub) as server:
        server.requests = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            check(Path(tmp).resolve(), server, args.models.resolve() if args.models else None)
        finally:
            server.shutdown()
            thread.join()

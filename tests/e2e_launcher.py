"""Exercise the documented local launch paths with real HTTP requests."""

import argparse
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ai-start.py"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(port, path, token=None, body=None, *, timeout=10):
    origin = f"http://127.0.0.1:{port}"
    headers = {"Origin": origin, "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(origin + path, headers=headers, data=data)
    with HTTP.open(request, timeout=timeout) as response:
        if response.headers.get_content_type() == "application/json":
            return json.load(response)
        return response.read()


def check_interfaces(keys):
    for port, path in [(8000, "/admin/"), (8001, "/"), (8000, "/docs"), (8001, "/docs")]:
        assert b"html" in call(port, path).lower(), path
    try:
        call(8000, "/admin/api/session", body={})
    except urllib.error.HTTPError as error:
        assert error.code in (401, 403)
    else:
        raise AssertionError("Unauthenticated admin login succeeded")
    rag = keys["RAGS_API_KEY"]
    call(8000, "/admin/api/session", rag, {})
    assert call(8000, "/capabilities", rag)["execution"]["workflow_owner"] == "agentic-system"
    call(8001, "/capabilities", keys["AGENT_API_KEY"])


def check_workflow(keys, document, first, *, neutrino=False):
    rag, agent = keys["RAGS_API_KEY"], keys["AGENT_API_KEY"]
    if first:
        call(
            8000,
            "/documents",
            rag,
            {
                "document_id": document,
                "title": "Policy",
                "text": "Session timeout is 30 minutes after inactivity.",
            },
        )
    assert call(8000, "/documents/" + document, rag)["title"] == "Policy"
    if neutrino:
        result = call(8000, "/query", rag, {
            "question": "What is the session timeout?", "mode": "sparse", "generate": True,
        }, timeout=100)
        assert "30 minutes" in result["answer"]
        assert any(c["document_id"] == document for c in result["citations"])
    workflow = call(8001, "/workflows", agent, {"goal": "What is the session timeout?"})
    for _ in range(800 if neutrino else 100):
        run = call(8001, "/workflows/" + workflow["id"], agent)
        if run["status"] in ("completed", "failed"):
            break
        time.sleep(0.25)
    assert run["status"] == "completed", run["status"]
    answer = run["steps"][-1]["result"]
    assert "30 minutes" in answer["answer"]
    if neutrino:
        assert any(c["document_id"] == document for c in answer["citations"])


def exercise(command, home):
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="1")
    private = home / ".rag-agent-local"
    document = uuid.uuid4().hex
    keys = None
    for label in ("install", "restart"):
        output = home / f"{label}.log"
        with output.open("w") as log:
            proc = subprocess.Popen(command, env=env, cwd=home, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 300
                while "Agent UI" not in output.read_text(errors="replace"):
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError(output.read_text(errors="replace")[-1200:])
                    time.sleep(0.3)
                credentials = private / "client.json"
                assert credentials.stat().st_mode & 0o077 == 0
                if keys is None:
                    keys = json.loads(credentials.read_text())
                    assert len(set(keys.values())) == 4
                    duplicate = subprocess.run(
                        [sys.executable, SCRIPT], env=env, capture_output=True, timeout=10
                    )
                    assert duplicate.returncode != 0 and b"Port 8000" in duplicate.stderr
                else:
                    assert keys == json.loads(credentials.read_text())
                check_interfaces(keys)
                check_workflow(keys, document, label == "install", neutrino="--neutrino-2" in command)
                assert not any(value in output.read_text() for value in keys.values())
                print(label, "UI, authentication, retrieval and workflow passed", flush=True)
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                proc.wait(timeout=30)
            assert proc.returncode == 0, proc.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["uv", "pip", "compose"])
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--neutrino-2", action="store_true",
                        help="Require a separately started Fermion server and validate both cited answers")
    args = parser.parse_args()
    if args.neutrino_2 and args.mode == "compose":
        parser.error("--neutrino-2 tests the Python launcher only")
    if args.mode == "compose":
        lines = (ROOT / "data/client.env").read_text().splitlines()
        check_interfaces(dict(shlex.split(line)[0].split("=", 1) for line in lines))
        return
    command = ["uv", "run", "--no-project", "--python", "3.12"] if args.mode == "uv" else [sys.executable]
    command.extend([str(SCRIPT), args.mode])
    if args.local:
        command.append("--local")
    if args.neutrino_2:
        command.append("--neutrino-2")
    with tempfile.TemporaryDirectory() as home:
        exercise(command, Path(home))


if __name__ == "__main__":
    main()

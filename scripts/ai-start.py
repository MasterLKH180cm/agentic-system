#!/usr/bin/env python3
"""本機開發用。python ai-start.py [auto|uv|pip]，Ctrl+C 停止，資料留在家目錄。"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HOME = Path.home() / ".rag-agent-local"
HOST = "127.0.0.1"
FERMION_PORT = 18082
SOURCES = {
    "RAGs": (
        "02efec5d00e505380c8abb37ca0f2109b22b40dc",
        "340b0132fcbcbe44b30ee8d6171743358ce178ccbd7f23f3601e75d200f20bf6",
    ),
    "agentic-system": (
        "8af9f3a4264b28852b95a0336bd3cbe67fe9ab50",
        "01afa997defe399d888d9716a810df262c6906878137a882c639fb7b6c016dfd",
    ),
}


def local_projects():
    root = Path(__file__).resolve().parents[1]
    projects = {}
    for path, package in [(root.parent / "RAGs", "rags"), (root, "agentic")]:
        spec = path / "pyproject.toml"
        if not spec.is_file() or not (path / package / "api.py").is_file():
            raise RuntimeError(
                "--local 需要相鄰的 RAGs 和 agentic-system，請從 agentic-system/scripts 啟動。"
            )
        projects[str(path)] = hashlib.sha256(spec.read_bytes()).hexdigest()
    return projects


def install_archives(command):
    with tempfile.TemporaryDirectory() as folder:
        for repo, (revision, expected_hash) in SOURCES.items():
            url = f"https://codeload.github.com/MasterLKH180cm/{repo}/tar.gz/{revision}"
            archive = Path(folder) / f"{repo}.tar.gz"
            with urllib.request.urlopen(url, timeout=90) as response:
                body = response.read(16 * 1024 * 1024)
            if hashlib.sha256(body).hexdigest() != expected_hash:
                raise RuntimeError(f"{repo} 原始碼校驗失敗，已停止安裝。")
            archive.write_bytes(body)
            command.append(str(archive))
        subprocess.run(command, check=True)


def install(method, local):
    projects = local_projects() if local else SOURCES
    env = HOME / f"venv-{method}-{sys.version_info.major}.{sys.version_info.minor}"
    if local:
        env = env.with_name(env.name + "-local")
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    stamp = env / "installed.json"
    manifest = json.dumps(projects, sort_keys=True)
    if python.is_file() and stamp.is_file() and stamp.read_text() == manifest:
        return str(python)
    print(f"首次安裝，使用 {method} 建立隔離環境。", flush=True)
    if method == "uv":
        if not shutil.which("uv"):
            raise RuntimeError("找不到 uv，請改用 python ai-start.py pip")
        if not python.exists():
            subprocess.run(["uv", "venv", "--python", sys.executable, str(env)], check=True)
        command = ["uv", "pip", "install", "--python", str(python)]
    else:
        subprocess.run([sys.executable, "-m", "venv", str(env)], check=True)
        command = [str(python), "-m", "pip", "install", "--disable-pip-version-check"]
    stamp.unlink(missing_ok=True)
    if local:
        for project in projects:
            command.extend(["-e", project])
        subprocess.run(command, check=True)
    else:
        install_archives(command)
    stamp.write_text(manifest)
    return str(python)


def credentials(*, reader=False):
    file = HOME / ("mcp-reader.json" if reader else "client.json")
    if not file.exists():
        names = ("RAGS_API_KEY",) if reader else (
            "AGENT_API_KEY", "RAGS_API_KEY", "AGENT_APPROVER_API_KEY", "AGENT_MCP_ADMIN_API_KEY",
        )
        keys = {name: secrets.token_urlsafe(32) for name in names}
        with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(keys, stream, indent=2)
    return json.loads(file.read_text())


def check_neutrino():
    # Direct connection only. A redirect, login page or other resident model
    # must never be treated as the requested local server.
    connection = http.client.HTTPConnection(HOST, FERMION_PORT, timeout=5)
    try:
        connection.request("GET", "/v1/models", headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError
        payload = json.loads(raw)
        models = payload.get("data") if isinstance(payload, dict) else None
        if (not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict)
                or models[0].get("id") != "neutrino-2"):
            raise ValueError
        window = models[0].get("context_window")
        if type(window) is not int or window < 24576:
            raise ValueError
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise RuntimeError(
            f"無法確認本機 Neutrino-2。請先執行 fermion serve neutrino-2 --host {HOST} "
            f"--port {FERMION_PORT} --ctx 32k --kv auto"
        ) from None
    finally:
        connection.close()


def settings(keys, *, neutrino=False):
    # 從乾淨的本機設定起跑，不載入現有服務的資料庫、雲端模型金鑰或 .env。
    local = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "LANG",
            "LC_ALL",
            "COMSPEC",
            "PATHEXT",
            "LD_LIBRARY_PATH",
        }
    }
    local.update(AI_PLATFORM_MODE="integrated", NO_PROXY="localhost,127.0.0.1")
    evidence = secrets.token_urlsafe(32)
    admin = keys["RAGS_API_KEY"]
    roles = {admin: ["admin"], evidence: ["evidence"]}
    if neutrino:
        reader = credentials(reader=True)["RAGS_API_KEY"]
        if not isinstance(reader, str) or len(reader) < 32 or reader in keys.values() or reader in roles:
            raise RuntimeError("請檢查獨立的 MCP 唯讀金鑰。")
        roles[reader] = ["mcp_reader"]
    rag = dict(
        local,
        RAGS_ENV="development",
        RAGS_DB_PATH=str(HOME / "rags.db"),
        RAGS_ADMIN_ENABLED="true",
        RAGS_ADMIN_DEV_HTTP="true",
        RAGS_KEYS_JSON=json.dumps(dict.fromkeys(roles, "local")),
        RAGS_KEY_ROLES_JSON=json.dumps(roles),
        RAGS_MODEL_PROVIDER="extractive",
        RAGS_EMBEDDING_PROVIDER="local",
    )
    agent = dict(
        local,
        AGENT_ENV="production",
        AGENT_DB_PATH=str(HOME / "agent.db"),
        AGENT_MODEL_PROVIDER="offline",
        AGENT_RAG_URL=f"http://{HOST}:8000",
        AGENT_KEYS_JSON=json.dumps({keys["AGENT_API_KEY"]: "local"}),
        AGENT_APPROVER_KEYS_JSON=json.dumps({keys["AGENT_APPROVER_API_KEY"]: "local"}),
        AGENT_MCP_ADMIN_KEYS_JSON=json.dumps({keys["AGENT_MCP_ADMIN_API_KEY"]: "local"}),
        AGENT_RAG_KEYS_JSON=json.dumps({"local": evidence}),
    )
    if neutrino:
        endpoint = f"http://{HOST}:{FERMION_PORT}/v1"
        rag.update(
            RAGS_MODEL_PROVIDER="openai",
            RAGS_GENERATION_MODEL="fermion/neutrino-2",
            RAGS_GENERATION_BASE_URL=endpoint,
            RAGS_GENERATION_PROTOCOL="fermion",
            RAGS_GENERATION_AUTH_MODE="none",
            RAGS_REASONING_EFFORT="low",
            RAGS_GENERATION_TOKENIZER_JSON='{"backend":"utf8_bytes"}',
            RAGS_CONTEXT_BUDGET="24576",
            RAGS_OUTPUT_BUDGET="2048",
            RAGS_FEATURES_JSON='{"image_captioning":false}',
        )
        # Agentic owns planning and synthesis. Evidence requests stay retrieval-only.
        agent.update(
            AGENT_MODEL_ROUTES_JSON=json.dumps([{
                "name": "neutrino-2-local", "preset": "neutrino-2-local",
                "auth_mode": "none", "base_url": endpoint,
            }]),
            AGENT_MAX_MODEL_OUTPUT_TOKENS="2048",
            AGENT_MAX_MODEL_TOKENS="24576",
        )
    return rag, agent


def launch(python, rag, agent):
    processes = []
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start(env, *args):
        proc = subprocess.Popen([python, "-I", "-m", *args], cwd=HOME, env=env)
        processes.append(proc)

    def check():
        if any(p.poll() is not None for p in processes):
            raise RuntimeError("服務意外停止，請查閱上方錯誤訊息。")

    try:
        for env, app, port in [(rag, "rags.api:app", 8000), (agent, "agentic.api:app", 8001)]:
            start(env, "uvicorn", app, "--host", HOST, "--port", str(port), "--no-access-log")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                check()
                try:
                    with http.open(f"http://{HOST}:{port}/live", timeout=1) as response:
                        if json.load(response).get("status") == "ok":
                            break
                except OSError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError(f"服務啟動逾時，Port {port}")
        start(agent, "agentic.worker")
        time.sleep(1)
        check()
        print(
            f"""
Agent UI    http://{HOST}:8001/        AGENT_API_KEY
RAG Admin   http://{HOST}:8000/admin/  RAGS_API_KEY
API docs    http://{HOST}:8001/docs    http://{HOST}:8000/docs
金鑰檔案    {HOME / "client.json"}
按 Ctrl+C 停止。金鑰請勿分享，僅供本機開發。
""",
            flush=True,
        )
        while True:
            check()
            time.sleep(0.5)
    finally:
        for p in reversed(processes):
            if p.poll() is None:
                p.terminate()
        for p in processes:
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", choices=["auto", "uv", "pip"], default="auto", nargs="?")
    parser.add_argument("--local", action="store_true", help="使用相鄰的 RAGs 與 agentic-system 原始碼")
    parser.add_argument("--neutrino-2", action="store_true",
                        help="兩個服務共用已啟動的本機 Fermion Neutrino-2，預設仍離線")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        raise RuntimeError("需使用 Python 3.11 以上，建議 Python 3.12。")
    method = args.installer
    if method == "auto":
        method = "uv" if shutil.which("uv") else "pip"
    for port in (8000, 8001):
        with socket.socket() as sock:
            # 允許 Unix 上剛停止的連線處於 TIME_WAIT，仍拒絕已有服務監聽的埠。
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, port))
                sock.listen(1)
            except OSError as error:
                raise RuntimeError(f"Port {port} 無法使用，請先停止使用此連接埠的服務。") from error
    if args.neutrino_2:
        check_neutrino()
        print(f"共用本機 Neutrino-2  http://{HOST}:{FERMION_PORT}/v1", flush=True)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    launch(install(method, args.local), *settings(credentials(), neutrino=args.neutrino_2))


if __name__ == "__main__":
    os.umask(0o077)
    sys.stdout.reconfigure(errors="replace")
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"啟動失敗。{error}")

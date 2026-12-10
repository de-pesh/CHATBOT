#!/usr/bin/env python3
"""Run the stack against infrastructure installed on this machine - no Docker.

Configuration is one file, `.env` in the repo root: copy `.env.sample` to
`.env` and edit it. Then:

    python local.py install     one .venv for chatbot-service + pip install -r requirements.txt
    python local.py check       is everything named in .env reachable?
    python local.py db          create the database and apply the schema now (optional:
                                chatbot-service does it itself when it starts)
    python local.py run         start chatbot-service (:8000) and the kb-worker
    python local.py ui          start the web UI dev server (:3006)

Standard library only, so it runs before anything is installed.
"""
import argparse
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SERVICE = ROOT / "chatbot-service"
UI = ROOT / "FE"
ENV_FILE = ROOT / ".env"
MODEL_DIR = SERVICE / "hf_models" / "gte-multilingual-base"

MAIN_PORT = 8000


# ---------------------------------------------------------------- .env ------

def load_env() -> dict:
    """The same KEY=VALUE format the services read; quotes and # comments handled."""
    if not ENV_FILE.exists():
        sys.exit(f"No {ENV_FILE.name} yet. Copy .env.sample to .env and edit it.")
    values = {}
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) > 1:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key.strip()] = value
    return values


# ------------------------------------------------------------ processes -----

def run(cmd: list, cwd: Path) -> None:
    print(f"\n$ {' '.join(map(str, cmd))}   (in {cwd.relative_to(ROOT)})")
    if subprocess.call(cmd, cwd=cwd) != 0:
        sys.exit(f"Failed: {' '.join(map(str, cmd))}")


def venv_dir(service: Path) -> Path:
    """Venv root for a service.

    On Windows, AppLocker/WDAC blocks DLL execution from Documents/. Put venvs
    in AppData\\Local instead, which is always in the allowlist. Override with
    CHATBOT_VENV_DIR env var if needed.
    """
    override = os.environ.get("CHATBOT_VENV_DIR")
    if override:
        return Path(override) / service.name
    if os.name == "nt":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local_app_data / "chatbot-venvs" / service.name
    return service / ".venv"


def venv_python(service: Path) -> str:
    """The interpreter of the service's venv."""
    root = venv_dir(service)
    exe = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not exe.exists():
        sys.exit(f"{service.name} has no venv yet. Run `python local.py install` first.\n  (expected: {exe})")
    return str(exe)


def ensure_venv(service: Path) -> str:
    """Creates the service venv if it is missing, and returns its interpreter."""
    root = venv_dir(service)
    marker = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not marker.exists():
        root.mkdir(parents=True, exist_ok=True)
        run([sys.executable, "-m", "venv", str(root)], service)
    return str(marker)


# ------------------------------------------------------------- install ------

def cmd_install(args) -> None:
    env = load_env()
    local_embeddings = env.get("EMBEDDING_TYPE", "remote").lower() == "local"

    python = ensure_venv(SERVICE)
    run([python, "-m", "pip", "install", "--quiet", "--upgrade", "pip"], SERVICE)

    req_files = ["requirements.txt"]
    if local_embeddings:
        req_files.append("requirements-local-embeddings.txt")
    run([python, "-m", "pip", "install", *[arg for f in req_files for arg in ("-r", f)]], SERVICE)

    if local_embeddings and not MODEL_DIR.exists():
        print("\nDownloading the embedding model (~600 MB, once) ...")
        code = (
            "from huggingface_hub import snapshot_download as d; "
            f"d('Alibaba-NLP/gte-multilingual-base', local_dir=r'{MODEL_DIR}'); "
            "d('Alibaba-NLP/new-impl')"
        )
        run([venv_python(SERVICE), "-c", code], SERVICE)
    print("\nInstalled. Next: python local.py check")


# --------------------------------------------------------------- check ------

def reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def cmd_check(args) -> None:
    env = load_env()
    problems = []

    def report(ok: bool, what: str, fix: str = "") -> None:
        print(f"  {'OK  ' if ok else 'FAIL'} {what}")
        if not ok:
            problems.append(fix or what)
            if fix:
                print(f"         -> {fix}")

    print("Tools")
    report(sys.version_info >= (3, 12), f"Python {sys.version_info.major}.{sys.version_info.minor} (need 3.12+)")
    node = shutil.which("node")
    node_major = 0
    if node:
        version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
        node_major = int(version.lstrip("v").split(".")[0] or 0) if version[:1] == "v" else 0
    report(node_major >= 22, f"Node {node_major or 'not found'} (need 22+, for the web UI)",
           "install Node 22 or newer: https://nodejs.org")

    print("Config (.env)")
    llm_type = env.get("LLM_TYPE", "litellm").lower()
    unused = tuple(p for p, t in (("AZURE_OPENAI_", "azure"), ("LITELLM_", "litellm")) if llm_type != t)
    unset = sorted(k for k, v in env.items() if "CHANGE_ME" in v and not k.startswith(unused))
    report(not unset, "no CHANGE_ME placeholders left", f"edit these in .env: {', '.join(unset)}")

    db_type = env.get("DB_TYPE", "mssql").lower()
    report(db_type == "mssql", f"DB_TYPE={db_type}", "DB_TYPE must be mssql")

    storage = env.get("STORAGE_TYPE", "local").lower()
    if storage == "local":
        path = env.get("LOCAL_STORAGE_PATH", "")
        report(bool(path) and Path(path).is_absolute(), f"LOCAL_STORAGE_PATH={path or '(unset)'} is absolute",
               "LOCAL_STORAGE_PATH must be an absolute path")

    llm = env.get("LLM_TYPE", "litellm").lower()
    needs = {
        "litellm": ["LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_MODEL_NAME"],
        "azure":   ["AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT_NAME"],
        "ollama":  ["LLM_API_URL", "MODEL_NAME"],
    }.get(llm)
    if needs is None:
        report(False, f"LLM_TYPE={llm}", "LLM_TYPE must be litellm, azure or ollama")
    else:
        missing = [k for k in needs if not env.get(k)]
        report(not missing, f"LLM_TYPE={llm} settings present", f"set in .env: {', '.join(missing)}")

    print("Infrastructure")
    redis = urlparse(env.get("REDIS_URL", ""))
    report(reachable(redis.hostname or "localhost", redis.port or 6379),
           f"Redis at {redis.hostname or 'localhost'}:{redis.port or 6379}", "start Redis, or fix REDIS_URL")

    mongo = urlparse(env.get("MONGO_CONNECTION_STRING", ""))
    if mongo.scheme == "mongodb":
        hostport = mongo.netloc.rpartition("@")[2].split(",")[0]
        host, _, port = hostport.partition(":")
        report(reachable(host or "localhost", int(port or 27017)),
               f"MongoDB at {host or 'localhost'}:{port or 27017}", "start MongoDB, or fix MONGO_CONNECTION_STRING")
    else:
        report(False, f"MONGO_CONNECTION_STRING={env.get('MONGO_CONNECTION_STRING') or '(unset)'}",
               "set MONGO_CONNECTION_STRING to a mongodb://host:port URL")

    conn = {}
    for item in env.get("DB_CONNECTION_STRING", "").split(";"):
        k, sep, v = item.partition("=")
        if sep:
            conn[k.strip().lower()] = v.strip()
    server = conn.get("server") or conn.get("data source") or "localhost"
    host, _, port = server.partition(",")
    port = port or conn.get("port") or 1433
    report(reachable(host, int(port)), f"mssql at {host}:{port}",
           "start SQL Server, or fix Server/Port in DB_CONNECTION_STRING")

    print("Ports")
    report(port_free(MAIN_PORT), f"{MAIN_PORT} free for chatbot-service",
           f"something is already listening on {MAIN_PORT}")

    if problems:
        sys.exit(f"\n{len(problems)} problem(s) above.")
    print("\nAll good. Next: python local.py run  (chatbot-service creates the database on its first start)")


# ------------------------------------------------------------------ db ------

def cmd_db(args) -> None:
    load_env()
    run([venv_python(SERVICE), "scripts/apply_schema.py", *args.rest], SERVICE)


# ----------------------------------------------------------------- run ------

def _pump(stream, label: str) -> None:
    for line in iter(stream.readline, ""):
        print(f"[{label}] {line}", end="", flush=True)


def _start(label: str, cmd: list, cwd: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
    )
    threading.Thread(target=_pump, args=(proc.stdout, label), daemon=True).start()
    return proc


def cmd_run(args) -> None:
    load_env()
    py = venv_python(SERVICE)
    uvicorn_cmd = [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(MAIN_PORT)]
    if args.reload:
        uvicorn_cmd.append("--reload")

    procs = {
        "chatbot-service": _start("chatbot-service", uvicorn_cmd, SERVICE),
        "kb-worker":       _start("kb-worker", [py, "-m", "app.worker.run"], SERVICE),
    }
    print(
        f"Starting: chatbot-service http://127.0.0.1:{MAIN_PORT}/docs\n"
        "          kb-worker (ingest queue)\n"
        "  (Ctrl+C stops both)"
    )
    failed = False
    try:
        while all(p.poll() is None for p in procs.values()):
            threading.Event().wait(1)
        dead = next(name for name, p in procs.items() if p.poll() is not None)
        print(f"\n{dead} exited with code {procs[dead].returncode}; stopping the other.")
        failed = True
    except KeyboardInterrupt:
        print("\nStopping ...")
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    if failed:
        sys.exit(1)


# ------------------------------------------------------------------ ui ------

def cmd_ui(args) -> None:
    npm = shutil.which("npm")
    if not npm:
        sys.exit("Node/npm is not installed or not on PATH.")
    if not (UI / "node_modules").exists():
        run([npm, "install"], UI)
    run([npm, "run", "dev"], UI)


# ---------------------------------------------------------------- main ------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("install", help="create a .venv and pip install requirements.txt; download the embedding model if EMBEDDING_TYPE=local").set_defaults(fn=cmd_install)
    sub.add_parser("check", help="verify .env and that Redis, MongoDB and the database are reachable").set_defaults(fn=cmd_check)
    db = sub.add_parser("db", help="create the database and apply the schema now; chatbot-service also does this at startup")
    db.add_argument("rest", nargs=argparse.REMAINDER)
    db.set_defaults(fn=cmd_db)
    r = sub.add_parser("run", help="start chatbot-service and the kb-worker")
    r.add_argument("--reload", action="store_true", help="restart chatbot-service when its code changes")
    r.set_defaults(fn=cmd_run)
    sub.add_parser("ui", help="start the web UI dev server").set_defaults(fn=cmd_ui)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return
    args.fn(args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Run chatbot-service locally against the production infrastructure.

The service runs on this machine (not inside OpenShift) but connects to the
prod SQL Server, MongoDB, Redis, and AI endpoints exactly as the pods do.
Configuration is sourced from openshift/01-secrets.yaml + 02-configmap.yaml
(already in the repo), so there is nothing to fill in by hand.

    python vm.py init       parse openshift/ YAMLs and write .env.vm
    python vm.py hosts      add llmapi.govai.ae to your hosts file (run as admin, once)
    python vm.py check      verify connectivity to every prod service
    python vm.py run        start chatbot-service + kb-worker on :8000

Standard library only.
"""
import argparse
import ctypes
import os
import platform
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

ROOT    = Path(__file__).resolve().parent
SERVICE = ROOT / "chatbot-service"
ENV_VM  = ROOT / ".env.vm"

MAIN_PORT = 8000

# llmapi.govai.ae has no public DNS.
# OpenShift pods use a hostAlias (04-deployment-chatbot-service.yaml).
# The VM needs the same entry in the system hosts file.
LLMAPI_HOST = "llmapi.govai.ae"
LLMAPI_IP   = "10.231.255.253"


# ------------------------------------------------------------------ yaml helpers

def _strip_yaml_quotes(value: str) -> str:
    """Remove surrounding single or double quotes from a YAML scalar."""
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1]
    return s


def _parse_openshift_configmap() -> dict[str, str]:
    """
    Parse the flat key: "value" pairs from openshift/02-configmap.yaml
    (the data: block).  Handles both quoted and unquoted scalars.
    Does not need a YAML library.
    """
    path = ROOT / "openshift" / "02-configmap.yaml"
    if not path.exists():
        return {}
    in_data = False
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^data\s*:", line):
            in_data = True
            continue
        if in_data:
            # Back to top-level key (no indent) that is not part of data
            if line and not line[0].isspace() and ":" in line and not line.startswith(" "):
                in_data = False
                continue
            m = re.match(r'^\s+([\w]+)\s*:\s*"?(.*?)"?\s*(?:#.*)?$', line)
            if m:
                result[m.group(1)] = _strip_yaml_quotes(m.group(2))
    return result


def _parse_openshift_secrets() -> dict[str, str]:
    """
    Parse the flat key: "value" pairs from openshift/01-secrets.yaml
    (the stringData: block).
    """
    path = ROOT / "openshift" / "01-secrets.yaml"
    if not path.exists():
        return {}
    in_data = False
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^stringData\s*:", line):
            in_data = True
            continue
        if in_data:
            if line and not line[0].isspace() and ":" in line and not line.startswith(" "):
                in_data = False
                continue
            m = re.match(r'^\s+([\w]+)\s*:\s*"?(.*?)"?\s*(?:#.*)?$', line)
            if m:
                result[m.group(1)] = _strip_yaml_quotes(m.group(2))
    return result


# ------------------------------------------------------------------ .env.vm --

def _default_storage_path() -> str:
    """A local folder for uploaded files (stands in for the OpenShift PVC)."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path.home() / ".local" / "share"
    return str(base / "chatbot-vm-filestore")


def cmd_init(args) -> None:
    if ENV_VM.exists() and not args.force:
        print(f".env.vm already exists. Use --force to overwrite.")
        return

    configmap = _parse_openshift_configmap()
    secrets   = _parse_openshift_secrets()

    if not configmap and not secrets:
        sys.exit(
            "Could not read openshift/02-configmap.yaml or 01-secrets.yaml.\n"
            "Make sure you are running from the repo root."
        )

    # Overrides: values that differ on the VM vs OpenShift
    vm_overrides: dict[str, str] = {
        # Point the base URL at localhost (not the cluster route)
        "CHATBOT_BASE_URL": "http://127.0.0.1:8000",
        # Allow the local dev UIs
        "CORS_ALLOWED_ORIGINS": (
            "http://localhost:3000,http://localhost:3006,"
            "http://127.0.0.1:3006,http://localhost:5173"
        ),
        # The worker calls the local service, not the in-cluster DNS name
        "CHATBOT_SERVICE_URL": "http://127.0.0.1:8000",
        # LOCAL_STORAGE_PATH: use a local folder (the PVC isn't mounted here)
        "LOCAL_STORAGE_PATH": os.environ.get("LOCAL_STORAGE_PATH") or _default_storage_path(),
    }

    # Merge: configmap → secrets → vm_overrides (later wins)
    merged = {**configmap, **secrets, **vm_overrides}
    # Drop keys that are build/docker-only or empty
    skip_prefixes = ("QUAY_", "COMPOSE_", "CONTAINER_", "MSSQL_",
                     "FRONTEND_", "REDIS_HOST_", "MONGO_HOST_",
                     "MAIN_SERVICE_HOST_", "CHATBOT_IMAGE", "FRONTEND_IMAGE",
                     "BASE_REGISTRY", "PIP_", "NPM_", "EPEL_", "EMBEDDING_MODE",
                     "HF_MODEL_MODE", "OCR_", "BUILD_SCRIPT", "VITE_")
    lines = [
        "# Auto-generated by vm.py from openshift/ manifests.",
        "# Do NOT commit — contains production credentials.",
        "# To regenerate: python vm.py init --force",
        "",
        "# --- from 02-configmap.yaml (with VM overrides) ---",
    ]
    for k, v in configmap.items():
        if any(k.startswith(p) for p in skip_prefixes):
            continue
        lines.append(f"{k}={vm_overrides.get(k, v)}")

    # LOCAL_STORAGE_PATH was not in the configmap (it's /mnt/filestore there)
    lines.append(f"LOCAL_STORAGE_PATH={vm_overrides['LOCAL_STORAGE_PATH']}")

    lines += ["", "# --- from 01-secrets.yaml ---"]
    for k, v in secrets.items():
        if any(k.startswith(p) for p in skip_prefixes):
            continue
        lines.append(f"{k}={v}")

    ENV_VM.write_text("\n".join(lines) + "\n", encoding="utf-8")
    storage = vm_overrides["LOCAL_STORAGE_PATH"]
    print(f"Wrote {ENV_VM.name}")
    print(f"  LOCAL_STORAGE_PATH = {storage}")
    print("Next steps:")
    print("  1. python vm.py hosts   (run as administrator, once)")
    print("  2. python vm.py check   (verify connectivity)")
    print("  3. python vm.py run     (start the service)")


def load_env_vm() -> dict[str, str]:
    if not ENV_VM.exists():
        sys.exit(f".env.vm not found. Run `python vm.py init` first.")
    values: dict[str, str] = {}
    for raw in ENV_VM.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


# ------------------------------------------------------------------ hosts ----

def _hosts_file() -> Path:
    if platform.system() == "Windows":
        return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "drivers" / "etc" / "hosts"
    return Path("/etc/hosts")


def _has_hosts_entry() -> bool:
    hosts = _hosts_file()
    if not hosts.exists():
        return False
    for line in hosts.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] == LLMAPI_IP and LLMAPI_HOST in parts[1:]:
            return True
    return False


def _is_admin() -> bool:
    if platform.system() == "Windows":
        try:
            return ctypes.windll.shell32.IsUserAnAdmin() != 0  # type: ignore[attr-defined]
        except Exception:
            return False
    return os.geteuid() == 0  # type: ignore[attr-defined]


def cmd_hosts(args) -> None:
    if _has_hosts_entry():
        print(f"OK  hosts entry already present: {LLMAPI_IP}  {LLMAPI_HOST}")
        return

    entry = f"{LLMAPI_IP}  {LLMAPI_HOST}  # chatbot VM dev\n"
    hosts = _hosts_file()

    if not _is_admin():
        print("The hosts file needs to be edited as administrator.")
        print(f"Add this line to {hosts} :")
        print(f"\n    {entry}")
        if platform.system() == "Windows":
            print("Re-run from an elevated (Run as Administrator) terminal:")
            print("    python vm.py hosts")
        else:
            print("Or run:  sudo python vm.py hosts")
        return

    with hosts.open("a", encoding="utf-8") as f:
        f.write(entry)
    print(f"Added: {entry.strip()}")
    print("Verify with: python vm.py check")


# ------------------------------------------------------------------ check ----

def _reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def cmd_check(args) -> None:
    env = load_env_vm()
    problems: list[str] = []

    def report(ok: bool, what: str, fix: str = "") -> None:
        print(f"  {'OK  ' if ok else 'FAIL'} {what}")
        if not ok:
            problems.append(fix or what)
            if fix:
                print(f"         -> {fix}")

    print("Hosts")
    report(
        _has_hosts_entry(),
        f"{LLMAPI_HOST} → {LLMAPI_IP} in hosts file",
        "run: python vm.py hosts  (as administrator)",
    )
    try:
        resolved = socket.gethostbyname(LLMAPI_HOST)
        report(resolved == LLMAPI_IP, f"{LLMAPI_HOST} resolves to {resolved}",
               f"expected {LLMAPI_IP}; check your hosts file")
    except socket.gaierror:
        report(False, f"{LLMAPI_HOST} not resolvable",
               "run: python vm.py hosts  (as administrator)")

    print("Prod infrastructure")
    # SQL Server
    conn_str = env.get("DB_CONNECTION_STRING", "")
    conn: dict[str, str] = {}
    for item in conn_str.split(";"):
        k, sep, v = item.partition("=")
        if sep:
            conn[k.strip().lower()] = v.strip()
    db_server = conn.get("server") or conn.get("data source") or "localhost"
    db_host, _, db_port_str = db_server.partition(",")
    db_port = int(db_port_str or conn.get("port") or 1433)
    report(_reachable(db_host, db_port), f"SQL Server at {db_host}:{db_port}",
           "check VPN/network access to the SQL Server host")

    # Redis
    redis_url = urlparse(env.get("REDIS_URL", ""))
    r_host = redis_url.hostname or "localhost"
    r_port = redis_url.port or 6379
    report(_reachable(r_host, r_port), f"Redis at {r_host}:{r_port}",
           "check VPN/network access to the Redis host")

    # MongoDB
    mongo_raw = env.get("MONGO_CONNECTION_STRING", "").split("?")[0]
    mongo_url = urlparse(mongo_raw)
    m_netloc = (mongo_url.netloc or "").rpartition("@")[2]
    m_host, _, m_port_str = m_netloc.partition(":")
    m_port = int(m_port_str or 27017)
    report(_reachable(m_host, m_port), f"MongoDB at {m_host}:{m_port}",
           "check VPN/network access to the MongoDB host")

    # LiteLLM / embedding endpoint
    report(_reachable(LLMAPI_IP, 443, timeout=5),
           f"LiteLLM API at {LLMAPI_IP}:443 ({LLMAPI_HOST})",
           "check VPN/firewall; and run: python vm.py hosts")

    print("Local storage")
    storage = env.get("LOCAL_STORAGE_PATH", "")
    if storage:
        p = Path(storage)
        try:
            p.mkdir(parents=True, exist_ok=True)
            report(True, f"LOCAL_STORAGE_PATH={storage}")
        except OSError as exc:
            report(False, f"LOCAL_STORAGE_PATH={storage}", f"cannot create: {exc}")
    else:
        report(False, "LOCAL_STORAGE_PATH is unset", "re-run: python vm.py init --force")

    print("Ports")
    report(_port_free(MAIN_PORT), f"{MAIN_PORT} free for chatbot-service",
           f"something already listening on port {MAIN_PORT}")

    if problems:
        sys.exit(f"\n{len(problems)} problem(s) above.")
    print(f"\nAll good. Run: python vm.py run")


# ------------------------------------------------------------------ run ------

def _venv_dir() -> Path:
    override = os.environ.get("CHATBOT_VENV_DIR")
    if override:
        return Path(override) / SERVICE.name
    if os.name == "nt":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local_app_data / "chatbot-venvs" / SERVICE.name
    return SERVICE / ".venv"


def _venv_python() -> str:
    root = _venv_dir()
    exe = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not exe.exists():
        sys.exit(
            f"No venv at {exe}\n"
            "Run `python local.py install` first to create the venv."
        )
    return str(exe)


def _pump(stream, label: str) -> None:
    for line in iter(stream.readline, ""):
        print(f"[{label}] {line}", end="", flush=True)


def _start(label: str, cmd: list, cwd: Path, extra_env: dict) -> subprocess.Popen:
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
        env={**os.environ, "PYTHONUNBUFFERED": "1", **extra_env},
    )
    threading.Thread(target=_pump, args=(proc.stdout, label), daemon=True).start()
    return proc


def cmd_run(args) -> None:
    env = load_env_vm()

    storage = env.get("LOCAL_STORAGE_PATH", "")
    if storage:
        Path(storage).mkdir(parents=True, exist_ok=True)

    py = _venv_python()
    uvicorn_cmd = [py, "-m", "uvicorn", "app.main:app",
                   "--host", "127.0.0.1", "--port", str(MAIN_PORT)]
    if args.reload:
        uvicorn_cmd.append("--reload")

    worker_cmd = [py, "-m", "app.worker.run"]

    # Pass .env.vm values as environment variables — avoids writing them to
    # any file uvicorn would pick up and potentially log.
    proc_env = {k: v for k, v in env.items() if v}

    # Parse prod hosts from the env for the status banner
    db_conn = env.get("DB_CONNECTION_STRING", "")
    db_server = ""
    for item in db_conn.split(";"):
        k, sep, v = item.partition("=")
        if sep and k.strip().lower() in ("server", "data source"):
            db_server = v.strip()
            break
    redis_url = urlparse(env.get("REDIS_URL", ""))
    mongo_raw = env.get("MONGO_CONNECTION_STRING", "").split("?")[0]
    mongo_url = urlparse(mongo_raw)
    m_host = (mongo_url.netloc or "").rpartition("@")[2]

    procs = {
        "chatbot-service": _start("chatbot-service", uvicorn_cmd, SERVICE, proc_env),
        "kb-worker":       _start("kb-worker",       worker_cmd,  SERVICE, proc_env),
    }

    print(
        f"\nStarted (connected to PROD):\n"
        f"  chatbot-service  http://127.0.0.1:{MAIN_PORT}/docs\n"
        f"  kb-worker        (ingest queue)\n"
        f"  SQL Server       {db_server}\n"
        f"  MongoDB          {m_host}\n"
        f"  Redis            {redis_url.hostname}:{redis_url.port}\n"
        f"  LiteLLM          https://{LLMAPI_HOST}\n"
        f"  Files            {storage}\n"
        f"\n  (Ctrl+C stops both)"
    )

    failed = False
    try:
        while all(p.poll() is None for p in procs.values()):
            threading.Event().wait(1)
        dead = next(name for name, p in procs.items() if p.poll() is not None)
        print(f"\n{dead} exited (code {procs[dead].returncode}); stopping the other.")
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


# ------------------------------------------------------------------ main -----

def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser(
        "init",
        help="parse openshift/ YAMLs and write .env.vm with prod config",
    )
    p_init.add_argument("--force", action="store_true", help="overwrite existing .env.vm")
    p_init.set_defaults(fn=cmd_init)

    sub.add_parser(
        "hosts",
        help=f"add {LLMAPI_HOST} → {LLMAPI_IP} to the system hosts file (run as admin, once)",
    ).set_defaults(fn=cmd_hosts)

    sub.add_parser(
        "check",
        help="verify connectivity to SQL Server, MongoDB, Redis, and the AI endpoint",
    ).set_defaults(fn=cmd_check)

    p_run = sub.add_parser(
        "run",
        help="start chatbot-service and kb-worker against prod infrastructure",
    )
    p_run.add_argument("--reload", action="store_true",
                        help="restart chatbot-service on code changes (debuggable)")
    p_run.set_defaults(fn=cmd_run)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return
    args.fn(args)


if __name__ == "__main__":
    main()

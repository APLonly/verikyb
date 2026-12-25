"""Disposable PostgreSQL/pgvector logical backup and restore drill; synthetic data only."""

import hashlib
import json
import os
import secrets
import subprocess
import time
import uuid

IMAGE = "pgvector/pgvector:0.8.2-pg16-bookworm@sha256:6d5c7b5aa3eb2098a2365f6d8cff723fded9e0e680757908b0b144b47f9c069c"


def run(*arguments, data=None, environment=None, timeout=60, allow_failure=False):
    result = subprocess.run(["docker", *arguments], input=data, env=environment, capture_output=True, timeout=timeout, check=False)
    if result.returncode and not allow_failure:
        raise RuntimeError(f"Local drill operation failed: {arguments[0]} (exit {result.returncode}).")
    return result


def start(name):
    env = {**os.environ, "POSTGRES_PASSWORD": secrets.token_hex(24)}
    run(
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        "verikyb.synthetic-backup-drill=true",
        "--network",
        "none",
        "--platform",
        "linux/amd64",
        "--pull",
        "never",
        "--memory",
        "768m",
        "--tmpfs",
        "/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
        "--security-opt",
        "no-new-privileges",
        "--env",
        "POSTGRES_PASSWORD",
        "--env",
        "POSTGRES_DB=drill",
        IMAGE,
        environment=env,
    )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        # Test TCP readiness so the initdb temporary Unix-socket-only server cannot pass.
        if run("exec", name, "pg_isready", "-h", "127.0.0.1", "-d", "drill", "-U", "postgres", allow_failure=True, timeout=5).returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError("Disposable PostgreSQL did not become ready.")


def sql(name, query):
    return run("exec", "-i", name, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "drill", "-At", data=query.encode()).stdout.decode().strip()


def drill():
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        raise RuntimeError("Use a local Docker engine.")
    host = run("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").stdout.decode().strip()
    if not host.startswith(("unix:///", "npipe:////./pipe/")):
        raise RuntimeError("Refusing a remote Docker engine.")
    suffix = uuid.uuid4().hex
    source, destination = "verikyb-backup-" + suffix, "verikyb-restore-" + suffix
    started = []
    start_time = time.monotonic()
    try:
        for name in (source, destination):
            # Register the unique name before start so a timeout still leaves a cleanup target.
            started.append(name)
            start(name)
        sql(source, "CREATE EXTENSION vector; CREATE TABLE sample(id int PRIMARY KEY, embedding vector(3)); INSERT INTO sample VALUES (1, '[1,2,3]'), (2, '[2,3,4]');")
        expected = sql(source, "SELECT id || ':' || embedding::text FROM sample ORDER BY id;")
        backup = run("exec", source, "pg_dump", "-U", "postgres", "-d", "drill", "--format=custom", "--no-owner", "--no-privileges", timeout=120).stdout
        if not backup.startswith(b"PGDMP") or len(backup) > 5 * 1024 * 1024:
            raise RuntimeError("Unexpected synthetic backup format or size.")
        if run("exec", "-i", destination, "pg_restore", "--list", data=backup[:8], allow_failure=True).returncode == 0:
            raise RuntimeError("Truncated backup unexpectedly passed.")
        run("exec", "-i", destination, "pg_restore", "-U", "postgres", "-d", "drill", "--exit-on-error", "--no-owner", "--no-privileges", data=backup, timeout=120)
        restored = sql(destination, "SELECT id || ':' || embedding::text FROM sample ORDER BY id;")
        vector = sql(destination, "SELECT extversion FROM pg_extension WHERE extname='vector';")
        if restored != expected or len(restored.splitlines()) != 2 or tuple(map(int, vector.split("."))) < (0, 8):
            raise RuntimeError("Restored data or vector extension differs.")
        result = {"status": "passed", "scope": "synthetic-local", "rows": 2, "pgvector": vector, "archiveSha256": hashlib.sha256(backup).hexdigest(), "archiveBytes": len(backup), "elapsedSeconds": round(time.monotonic() - start_time, 2), "corruptArchiveRejected": True}
    finally:
        for name in reversed(started):
            inspect = run("inspect", "--format", '{{index .Config.Labels "verikyb.synthetic-backup-drill"}}', name, allow_failure=True)
            if inspect.returncode == 0:
                if inspect.stdout.decode().strip() != "true":
                    raise RuntimeError("Unexpected cleanup target.")
                run("stop", "--timeout", "10", name, timeout=25)
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(drill(), indent=2))
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
        raise SystemExit("Synthetic backup/restore drill incomplete.") from None

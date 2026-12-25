"""Smoke-test a local build with a disposable Compose project. Never publish a release."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATABASE_IMAGE = "pgvector/pgvector:0.8.2-pg16-bookworm@sha256:6d5c7b5aa3eb2098a2365f6d8cff723fded9e0e680757908b0b144b47f9c069c"
API_COMMAND = ["uvicorn", "verikyb.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]


def run(*args: str, timeout: int = 45) -> str:
    try:
        result = subprocess.run(args, cwd=HERE, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as _error:
        raise SystemExit("Local Docker or Compose command unavailable or timed out.") from None
    if result.returncode:
        operation = args[args.index("compose.smoke.yaml") + 1] if "compose.smoke.yaml" in args else args[1]
        if operation == "up":
            # Compose reports mount, pull and health errors here. It never prints the generated keys.
            print("\n".join(result.stderr.strip().splitlines()[-5:]), file=sys.stderr, flush=True)
        raise SystemExit(f"Local Docker {operation} failed with exit {result.returncode}.")
    return result.stdout.strip()


def validate_config(config: dict, tag: str) -> None:
    services = config["services"]
    if set(services) != {"api", "ui", "database", "init-keys"} or services["database"]["image"] != DATABASE_IMAGE:
        raise SystemExit("Unexpected services or PostgreSQL image.")
    if set(config["networks"]) != {"app", "frontend", "storage"} or not all(n.get("internal") is True for n in config["networks"].values()):
        raise SystemExit("Smoke tests require internal networks.")
    if any(s.get("ports") or s.get("privileged") for s in services.values()):
        raise SystemExit("Published ports and privileged services are forbidden.")
    if services["init-keys"].get("network_mode") != "none":
        raise SystemExit("Key generation must be isolated.")
    for name, networks in (("api", {"app", "storage"}), ("ui", {"app", "frontend"}), ("database", {"storage"})):
        if set(services[name].get("networks", {})) != networks:
            raise SystemExit(f"Unexpected network access for {name}.")
    for name in ("api", "ui", "init-keys"):
        service = services[name]
        if service["image"] != tag or not service.get("read_only") or "ALL" not in service.get("cap_drop", []):
            raise SystemExit(f"Unsafe image or filesystem configuration for {name}.")
        if "no-new-privileges:true" not in service.get("security_opt", []):
            raise SystemExit(f"Missing privilege restriction for {name}.")
        if name != "init-keys" and service.get("user") != "10001:10001":
            raise SystemExit("Application must run as UID and GID 10001.")


def interrupted(_signum: int, _frame: object) -> None:
    raise SystemExit("Smoke test interrupted.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("image", help="Already-built local backend image tag")
    parser.add_argument("--expected-id", help="Local immutable image ID verified by the CI builder")
    parser.add_argument("--prepare-database", action="store_true", help="Fetch the pinned database image on a fresh host")
    args = parser.parse_args()
    if not re.fullmatch(r"verikyb-local:phase2(?:-[a-z0-9]+)?|verikyb-backend:ci-[1-9][0-9]*-[1-9][0-9]*", args.image):
        raise SystemExit("Expected the local preview tag or a CI run and attempt tag.")
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        raise SystemExit("Use a local Docker engine with no host or context overrides.")
    engine = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not engine.startswith(("unix:///", "npipe:////./pipe/")):
        raise SystemExit("Refusing to run on a remote Docker engine.")
    info = run("docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}} {{.Config.User}}", args.image)
    if not re.fullmatch(r"sha256:[a-f0-9]{64} linux/amd64 10001:10001", info):
        raise SystemExit("Expected the non-root Linux amd64 application image.")
    image_id = info.split()[0]
    if args.expected_id is not None and image_id != args.expected_id:
        raise SystemExit("Selected tag differs from the inspected build.")
    if args.image.startswith("verikyb-backend:ci-") and not args.expected_id:
        raise SystemExit("CI requires the builder's image ID.")
    command = json.loads(run("docker", "image", "inspect", "--format", "{{json .Config.Cmd}}", args.image))
    if command != API_COMMAND:
        raise SystemExit("Unexpected API startup command.")
    project = "verikyb-smoke-" + uuid.uuid4().hex
    os.environ.pop("COMPOSE_ENV_FILES", None)
    os.environ.update(COMPOSE_DISABLE_ENV_FILE="1", VERIKYB_SMOKE_IMAGE=args.image)
    cli = ["docker-compose"] if shutil.which("docker-compose") else ["docker", "compose"]
    compose = [*cli, "-p", project, "-f", "compose.yaml", "-f", "compose.smoke.yaml"]
    config = json.loads(run(*compose, "config", "--format", "json"))
    validate_config(config, args.image)
    if args.prepare_database:
        run("docker", "pull", "--platform", "linux/amd64", DATABASE_IMAGE, timeout=180)
    print(f"Checking {image_id} in {project}", file=sys.stderr, flush=True)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        run(*compose, "up", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "225", timeout=270)
        for service in ("init-keys", "api", "ui"):
            cid = run(*compose, "ps", "--all", "--quiet", service)
            if not re.fullmatch(r"[a-f0-9]{64}", cid) or run("docker", "inspect", "--format", "{{.Image}}", cid) != image_id:
                raise SystemExit(f"Unexpected runtime image for {service}.")
        result = json.loads(run(*compose, "exec", "-T", "ui", "python", "/opt/preview/smoke.py"))
        if result != {"health": 200, "docs": 200, "openapi": 200}:
            raise SystemExit("Unexpected private HTTP verification result.")
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        run(*compose, "down", "--volumes", "--timeout", "30", timeout=120)
    print(json.dumps({"imageId": image_id, "smoke": result}))


if __name__ == "__main__":
    main()

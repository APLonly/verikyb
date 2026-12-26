"""Offline regression tests for the release-image Compose verifier."""

import json
import runpy
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

RUNNER = Path(__file__).resolve().parents[1] / "local" / "verify_image.py"
SMOKE = RUNNER.with_name("smoke.py")
TAG = "verikyb-backend:ci-123-1"
IMAGE = "sha256:" + "a" * 64
RESULT = {"health": 200, "docs": 200, "openapi": 200}


@pytest.mark.parametrize(("problem", "message"), [(None, None), ("ui", "UI readiness"), ("api", "API readiness"), ("login", "demo accounts")])
def test_ui_probe_uses_stable_health_and_authenticated_login(problem, message, monkeypatch):
    smoke = runpy.run_path(str(SMOKE))["main"]

    def check(host, _port, path):
        if path == "/health":
            healthy = problem != ("ui" if host == "127.0.0.1" else "api")
            return json.dumps({"status": "ok" if healthy else "failed"}).encode()
        if path == "/":
            return b"<html>Welcome to VeriKYB</html>"
        assert path == "/login"
        return b"<html>Sign in</html>" if problem == "login" else b'<button name="user_id">Demo</button>'

    monkeypatch.setattr(sys, "argv", ["smoke.py", "--ui-only"])
    monkeypatch.setitem(smoke.__globals__, "check", check)
    if message is None:
        smoke()
    else:
        with pytest.raises(SystemExit, match=message):
            smoke()


def candidate(database):
    app = {"image": TAG, "read_only": True, "user": "10001:10001", "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"]}
    return {
        "services": {
            "api": {**app, "networks": {"app": {}, "storage": {}}},
            "ui": {**app, "networks": {"app": {}, "frontend": {}}},
            "site": {**app, "networks": {"app": {}, "storage": {}}},
            "init-keys": {**app, "user": "0:0", "network_mode": "none"},
            "database": {"image": database, "networks": {"storage": {}}},
        },
        "networks": {name: {"internal": True} for name in ("frontend", "storage", "app")},
    }


@pytest.mark.parametrize("problem", ["ports", "public", "ui_database", "privileged", "root", "mutable_database", "writable", "capabilities", "site_public"])
def test_unsafe_stack_fails_before_start(problem):
    runner = runpy.run_path(str(RUNNER))
    config = candidate(runner["DATABASE_IMAGE"])
    services = config["services"]
    match problem:
        case "ports":
            services["ui"]["ports"] = [{"published": "5000"}]
        case "public":
            config["networks"]["frontend"]["internal"] = False
        case "ui_database":
            services["ui"]["networks"]["storage"] = {}
        case "privileged":
            services["api"]["privileged"] = True
        case "root":
            services["ui"]["user"] = "0:0"
        case "mutable_database":
            services["database"]["image"] = "pgvector/pgvector:latest"
        case "writable":
            services["api"]["read_only"] = False
        case "capabilities":
            services["ui"]["cap_drop"] = []
        case "site_public":
            services["site"]["networks"]["frontend"] = {}
    with pytest.raises(SystemExit):
        runner["validate_config"](config, TAG)


@pytest.mark.parametrize("failure", ["start", "wrong_image", "probe", "malformed", "cleanup", None])
def test_only_emit_evidence_after_private_checks_and_cleanup(monkeypatch, capsys, failure):
    runner = runpy.run_path(str(RUNNER))
    calls = []

    def command(*args, timeout=45):
        calls.append(args)
        if args[:2] == ("docker", "context"):
            return "unix:///var/run/docker.sock"
        if args[:2] == ("docker", "image"):
            if ".Config.Cmd" in args[-2]:
                return json.dumps(runner["SITE_COMMAND"])
            return f"{IMAGE} linux/amd64 10001:10001"
        if args[:2] == ("docker", "inspect"):
            return "sha256:" + "b" * 64 if failure == "wrong_image" else IMAGE
        if "config" in args:
            return json.dumps(candidate(runner["DATABASE_IMAGE"]))
        if "up" in args:
            assert "--no-build" in args
            assert args[args.index("--pull") + 1] == "never"
            if failure == "start":
                raise SystemExit(1)
        elif "ps" in args:
            return "b" * 64
        elif "exec" in args:
            if failure == "probe":
                raise SystemExit(1)
            return "{}" if failure == "malformed" else json.dumps(RESULT)
        elif "down" in args:
            if failure == "cleanup":
                raise SystemExit(1)
        else:
            pytest.fail("Unexpected Docker command")
        return ""

    monkeypatch.setattr(sys, "argv", ["verify_image.py", TAG, "--expected-id", IMAGE])
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    for key in ("DOCKER_CONTEXT", "DOCKER_HOST", "COMPOSE_ENV_FILES", "VERIKYB_SMOKE_IMAGE", "COMPOSE_DISABLE_ENV_FILE"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    monkeypatch.setitem(runner["main"].__globals__, "run", command)
    if failure:
        with pytest.raises(SystemExit):
            runner["main"]()
        assert not capsys.readouterr().out
    else:
        runner["main"]()
        assert json.loads(capsys.readouterr().out) == {"imageId": IMAGE, "smoke": RESULT}
    (up,) = [args for args in calls if "up" in args]
    (down,) = [args for args in calls if "down" in args]
    assert up[up.index("-p") + 1] == down[down.index("-p") + 1]
    assert "--volumes" in down


def test_every_mounted_path_is_in_git():
    """Docker Desktop creates a missing mount source. Docker on the Linux build agent refuses to start."""
    compose = yaml.safe_load((RUNNER.with_name("compose.yaml")).read_text(encoding="utf-8"))
    sources = {volume["source"] for service in compose["services"].values() for volume in service.get("volumes", []) if isinstance(volume, dict)}
    assert sources
    for source in sources:
        tracked = subprocess.run(["git", "ls-files", "--", source], cwd=RUNNER.parent, capture_output=True, text=True, check=True).stdout
        assert tracked, f"{source} is mounted but is not in git"


def test_failed_start_shows_the_docker_error(monkeypatch, capsys):
    runner = runpy.run_path(str(RUNNER))["run"]
    failed = subprocess.CompletedProcess([], 1, "", "progress\nbind source path does not exist")
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: failed)
    with pytest.raises(SystemExit, match="Docker up failed"):
        runner("docker", "compose", "-f", "compose.smoke.yaml", "up")
    assert "bind source path does not exist" in capsys.readouterr().err

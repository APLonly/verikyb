"""Run the API privately and the UI in front of it, in one container.

The UI listens on `$PORT` (8000 without one). The API listens on the container's own loopback
address, so nothing outside the container can reach it. The UI starts once the API answers. If
either stops, or the API stops answering, both stop and the platform restarts the container.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.request

START_SECONDS = 150  # just under what the deployment's startup probe allows
STOP_SECONDS = 20  # the platform kills the container 30 seconds after asking it to stop
CHECK_SECONDS = 30
MISSES = 3  # checks in a row without an answer
# Each process gets only the secrets it uses.
API_ONLY = (
    "VERIKYB_DATABASE_URL",
    "VERIKYB_TEST_DATABASE_URL",
    "VERIKYB_SMTP_PASSWORD",
    "VERIKYB_COMPANIES_HOUSE_API_KEY",
    "VERIKYB_FCA_API_KEY",
    "VERIKYB_LANGFUSE_SECRET_KEY",
    "MESH_API_KEY",
)
UI_ONLY = ("VERIKYB_WEB_SECRET_KEY",)


def ports(environment):
    value = environment.get("PORT") or "8000"
    if not (value.isascii() and value.isdigit() and 1024 <= int(value) <= 65535):
        raise SystemExit("PORT must be a number from 1024 to 65535.")
    public = int(value)
    return public, 8001 if public != 8001 else 8002


def plan(environment):
    """The two commands, each with its own environment."""
    public, private = ports(environment)
    shared = {**environment, "VERIKYB_API_TOKEN": environment.get("VERIKYB_API_TOKEN") or secrets.token_hex(32)}
    api_environment = {name: value for name, value in shared.items() if name not in UI_ONLY}
    ui_environment = {name: value for name, value in shared.items() if name not in API_ONLY}
    ui_environment["VERIKYB_API_URL"] = f"http://127.0.0.1:{private}"
    api = ["uvicorn", "verikyb.api.app:create_app", "--factory", "--host", "127.0.0.1", "--port", str(private), "--workers", "1", "--no-access-log"]
    ui = ["gunicorn", "--config", "python:verikyb.web.gunicorn_conf", "--bind", f"0.0.0.0:{public}"]
    return (api, api_environment), (ui, ui_environment), f"http://127.0.0.1:{private}/health"


def answers(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            return response.status == 200 and json.loads(response.read(4096)).get("status") == "ok"
    except OSError, ValueError, AttributeError:
        return False


def wait_until_ready(process, url):
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SystemExit(f"The API stopped while starting, with exit code {process.returncode}.")
        if answers(url):
            return
        time.sleep(0.5)
    raise SystemExit("The API did not answer in time.")


def watch(processes, url):
    """Return only by raising: a healthy pair runs until the platform stops the container."""
    misses, next_check = 0, time.monotonic() + CHECK_SECONDS
    while True:
        for name, process in processes.items():
            if process.poll() is not None:
                raise SystemExit(f"The {name} stopped with exit code {process.returncode}.")
        if time.monotonic() >= next_check:
            misses = 0 if answers(url) else misses + 1
            if misses >= MISSES:
                raise SystemExit("The API stopped answering.")
            next_check = time.monotonic() + CHECK_SECONDS
        time.sleep(0.5)


def stop(processes):
    """The UI first, so its last requests can still reach the API."""
    deadline = time.monotonic() + STOP_SECONDS
    for process in reversed(processes.values()):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=max(1, (deadline - time.monotonic()) / 2))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def asked_to_stop(_number, _frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, asked_to_stop)
    api, ui, url = plan(os.environ)
    processes = {}
    try:
        processes["API"] = subprocess.Popen(api[0], env=api[1])
        wait_until_ready(processes["API"], url)
        processes["UI"] = subprocess.Popen(ui[0], env=ui[1])
        watch(processes, url)
    except KeyboardInterrupt:
        print("Asked to stop.", file=sys.stderr, flush=True)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        stop(processes)


if __name__ == "__main__":
    main()

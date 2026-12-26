"""The launcher that runs the UI and the private API in one container. No process or port is opened."""

import runpy
import subprocess
import types
from pathlib import Path

import pytest

SERVE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "container" / "serve.py"))
SECRETS = {"VERIKYB_DATABASE_URL": "db", "VERIKYB_API_TOKEN": "token", "VERIKYB_WEB_SECRET_KEY": "web", "PATH": "/bin"}


class Process:
    def __init__(self, returncode=None, stubborn=False):
        self.returncode, self.stubborn, self.calls = returncode, stubborn, []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")

    def kill(self):
        self.calls.append("kill")
        self.stubborn = False

    def wait(self, timeout=None):
        if self.stubborn:
            raise subprocess.TimeoutExpired("process", timeout)
        self.returncode = self.returncode or 0


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    fake = types.SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setitem(SERVE["watch"].__globals__, "time", fake)
    return now


def answer(monkeypatch, values):
    results = iter(values)
    monkeypatch.setitem(SERVE["watch"].__globals__, "answers", lambda _url: next(results))


def test_only_the_ui_listens_outside_the_container():
    (api, _), (ui, ui_environment), url = SERVE["plan"]({**SECRETS, "PORT": "9000"})
    assert api[api.index("--host") + 1] == "127.0.0.1"
    assert ui[ui.index("--bind") + 1] == "0.0.0.0:9000"
    assert ui_environment["VERIKYB_API_URL"] + "/health" == url == "http://127.0.0.1:8001/health"


def test_the_two_never_share_a_port():
    for port in ("", "8000", "8001", "8002"):
        public, private = SERVE["ports"]({"PORT": port})
        assert public != private


@pytest.mark.parametrize("port", ["80", "0", "65536", "-1", "8000; id", "٨٠٠٠"])
def test_a_bad_port_is_refused(port):
    with pytest.raises(SystemExit, match="PORT"):
        SERVE["ports"]({"PORT": port})


def test_each_process_gets_only_its_own_secrets():
    (_, api), (_, ui), _ = SERVE["plan"]({**SECRETS, "MESH_API_KEY": "model"})
    assert "VERIKYB_WEB_SECRET_KEY" not in api
    assert not {"VERIKYB_DATABASE_URL", "MESH_API_KEY"} & set(ui)
    assert api["VERIKYB_API_TOKEN"] == ui["VERIKYB_API_TOKEN"] == "token"


def test_without_a_token_the_two_share_a_new_random_one():
    environment = {"PATH": "/bin"}
    (_, api), (_, ui), _ = SERVE["plan"](environment)
    assert api["VERIKYB_API_TOKEN"] == ui["VERIKYB_API_TOKEN"]
    assert len(api["VERIKYB_API_TOKEN"]) == 64
    assert SERVE["plan"](environment)[0][1]["VERIKYB_API_TOKEN"] != api["VERIKYB_API_TOKEN"]


def test_an_api_that_stops_or_never_answers_fails_the_start(clock, monkeypatch):
    answer(monkeypatch, iter(lambda: False, True))
    with pytest.raises(SystemExit, match="exit code 3"):
        SERVE["wait_until_ready"](Process(returncode=3), "url")
    with pytest.raises(SystemExit, match="in time"):
        SERVE["wait_until_ready"](Process(), "url")
    assert clock[0] == SERVE["START_SECONDS"]


@pytest.mark.parametrize("name", ["API", "UI"])
def test_either_process_stopping_ends_the_container(name, clock):
    processes = {"API": Process(), "UI": Process()}
    processes[name].returncode = 0
    with pytest.raises(SystemExit, match=f"The {name} stopped"):
        SERVE["watch"](processes, "url")


def test_only_missed_answers_in_a_row_end_the_container(clock, monkeypatch):
    answer(monkeypatch, [False, False, True, False, False, False])
    with pytest.raises(SystemExit, match="stopped answering"):
        SERVE["watch"]({"API": Process(), "UI": Process()}, "url")
    assert clock[0] >= 6 * SERVE["CHECK_SECONDS"]


def test_stopping_asks_both_and_kills_one_that_ignores_it(clock):
    processes = {"API": Process(stubborn=True), "UI": Process()}
    SERVE["stop"](processes)
    assert processes["UI"].calls == ["terminate"]
    assert processes["API"].calls == ["terminate", "kill"]

"""The settings of the UI's production web server. gunicorn cannot be imported on Windows, so what it
accepts is read from its source."""

import re
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

from flask import Flask

from verikyb.web import gunicorn_conf

from .conftest import WEB_SETTINGS


def test_gunicorn_knows_every_setting() -> None:
    """It ignores one it does not know, so a misspelled setting would go unnoticed."""
    gunicorn = find_spec("gunicorn")
    assert gunicorn
    assert gunicorn.origin
    known = set(re.findall(r'^    name = "(\w+)"$', (Path(gunicorn.origin).parent / "config.py").read_text(encoding="utf-8"), re.M))

    assert {name for name in vars(gunicorn_conf) if not name.startswith("_")} <= known


def test_it_serves_the_ui() -> None:
    module, _, factory = gunicorn_conf.wsgi_app.partition(":")

    assert isinstance(getattr(import_module(module), factory.removesuffix("()"))(WEB_SETTINGS), Flask)

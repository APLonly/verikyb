import os
import re
from pathlib import Path

import pytest
from flask import Flask
from flask.testing import FlaskClient
from pydantic import HttpUrl

from verikyb.settings import Settings, get_settings
from verikyb.web import app as web_app
from verikyb.web.app import SETTINGS_KEY, STATIC, create_app

SETTINGS = Settings(api_url=HttpUrl("http://api.test:9000"), api_timeout_seconds=3)


@pytest.fixture
def web() -> FlaskClient:
    return create_app(SETTINGS).test_client()  # the first page asks the API nothing of a visitor


def test_the_app_is_built_from_the_settings_it_is_given() -> None:
    assert create_app(SETTINGS).extensions[SETTINGS_KEY] is SETTINGS


def test_without_settings_the_app_reads_them_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERIKYB_API_URL", "http://api.from-env.test:8100")
    get_settings.cache_clear()
    try:
        app: Flask = create_app()
    finally:
        get_settings.cache_clear()  # later tests must not see this environment

    assert str(app.extensions[SETTINGS_KEY].api_url) == "http://api.from-env.test:8100/"


def test_each_app_is_built_fresh() -> None:
    assert create_app(SETTINGS) is not create_app(SETTINGS)


def test_home_renders_inside_the_shared_layout(web: FlaskClient) -> None:
    page = web.get("/")

    assert page.status_code == 200
    assert page.mimetype == "text/html"
    assert "<h1" in page.text
    assert "Know who you are doing business with" in page.text
    # From base.html, so every page that extends it has them.
    assert '<html lang="en">' in page.text
    assert "<title>VeriKYB</title>" in page.text
    assert 'href="#main">Skip to main content' in page.text
    assert '<main id="main"' in page.text
    assert re.search(r'<a class="navbar-brand" href="/">\s*<svg [^>]*aria-hidden="true".*?</svg> VeriKYB</a>', page.text, re.DOTALL)
    assert "not legal or compliance advice" in page.text


def test_the_stylesheet_is_pinned_and_integrity_checked(web: FlaskClient) -> None:
    page = web.get("/").text

    assert "bootstrap@5.3.8/dist/css/bootstrap.min.css" in page
    assert 'integrity="sha384-' in page
    assert 'crossorigin="anonymous"' in page


# The static files: kept by the browser, and fetched again as soon as they change


def test_a_static_file_is_kept_for_a_month_under_an_address_that_says_when_it_changed(web: FlaskClient) -> None:
    page = web.get("/").text

    for name in ("verikyb.css", "app.js"):
        found = re.search(rf'"(/static/{re.escape(name)}\?v=(\d+))"', page)
        assert found, name
        assert int(found[2]) == int((STATIC / name).stat().st_mtime)
        kept = web.get(found[1])
        assert kept.status_code == 200
        assert kept.cache_control.max_age == 30 * 24 * 60 * 60


def test_a_changed_static_file_gets_a_new_address(web: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for path in STATIC.glob("*.*"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
        os.utime(tmp_path / path.name, (1_800_000_000, 1_800_000_000))
    monkeypatch.setattr(web_app, "STATIC", tmp_path)

    assert "/static/verikyb.css?v=1800000000" in web.get("/").text


def test_the_font_is_asked_for_by_the_address_the_stylesheet_uses(web: FlaskClient) -> None:
    """Preloaded under any other address, it would be fetched twice."""
    [preloaded] = re.findall(r'<link rel="preload" href="([^"]+)" as="font"', web.get("/").text)

    in_stylesheet = {f"/static/{name}" for name in re.findall(r'url\("?([^")]+\.woff2)"?\)', (STATIC / "verikyb.css").read_text(encoding="utf-8"))}

    assert preloaded in in_stylesheet
    assert web.get(preloaded).status_code == 200


def test_an_unknown_page_is_not_found(web: FlaskClient) -> None:
    assert web.get("/no-such-page").status_code == 404

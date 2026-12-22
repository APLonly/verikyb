"""The README and the two documents with its details kept true to the app: the screen map lists every
route the UI serves and nothing it does not, every tab with the label the page shows, the demo users
as they are, and docs/running.md the synthetic customers with their scenarios. The make targets,
links and paths they name all exist."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml
from flask import Flask, url_for

from verikyb.accounts.store import DEMO_USERS
from verikyb.models import WORKSPACE_TABS, Workspace
from verikyb.web.app import create_app

from .conftest import WEB_SETTINGS

ROOT = Path(__file__).resolve().parents[2]
README, RUNNING, SCREEN_MAP = ROOT / "README.md", ROOT / "docs" / "running.md", ROOT / "docs" / "screen-map.md"
DOCUMENTS = {path: path.read_text(encoding="utf-8") for path in (README, RUNNING, SCREEN_MAP)}
EXAMPLE_ID = "KYB-01"
TAB_VIEWS = {Workspace.DUE_DILIGENCE: "due_diligence.workspace", Workspace.CUSTOMER: "customers.workspace"}
JURISDICTIONS = {"uk_companies": "United Kingdom", "india_companies": "India"}


def table(heading: str, document: Path = SCREEN_MAP) -> list[list[str]]:
    """The rows of the first table under the heading (any level), each a list of its cells, without
    the header; a cell that is one code span loses its backticks."""
    match = re.search(rf"^#+ {re.escape(heading)}\n(.*?)(?=^#+ |\Z)", DOCUMENTS[document], re.M | re.S)
    assert match, f"{document.name} has no heading '{heading}'"
    lines = [line for line in match.group(1).splitlines() if line.startswith("|")]
    assert len(lines) > 2, f"{document.name}: no table under '{heading}'"
    cells = [[cell.strip() for cell in line.strip().strip("|").split(" | ")] for line in lines[2:]]
    return [[cell[1:-1] if re.fullmatch(r"`[^`]+`", cell) else cell for cell in row] for row in cells]


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(WEB_SETTINGS)


def listed() -> list[tuple[str, str]]:
    """Every (method, URL) the screen map lists: pages and tabs, and what the pages call."""
    pages = [(method.strip(), url) for _, methods, url, _ in table("Pages") for method in methods.split(",")]
    tabs = [("GET", url) for _, _, url, _ in table("Workspace tabs")]
    behind = [(method.strip(), url) for methods, url, _ in table("Behind the pages") for method in methods.split(",")]
    return pages + tabs + behind


def pattern(rule: str) -> re.Pattern[str]:
    """What a URL for the rule looks like in the screen map: the example request ID, a value an `any`
    allows or its name in angle brackets, and any other part as its name: `<message_id>`."""
    parts = []
    for literal, converter, name in re.findall(r"([^<]*)(?:<(?:(\w+(?:\([^)]*\))?):)?(\w+)>)?", rule):
        parts.append(re.escape(literal))
        if not name:
            continue
        if converter == "request_id":
            parts.append(re.escape(EXAMPLE_ID))
        elif converter.startswith("any("):
            values = [value.strip().strip("\"'") for value in converter[4:-1].split(",")]
            parts.append("(?:" + "|".join(map(re.escape, [*values, f"<{name}>"])) + ")")
        else:
            parts.append(re.escape(f"<{name}>"))
    return re.compile("".join(parts))


def routes(app: Flask) -> list[tuple[str, re.Pattern[str], str]]:
    """Every (method, URL pattern, endpoint) the UI serves, but its static files."""
    return [(method, pattern(rule.rule), rule.endpoint) for rule in app.url_map.iter_rules() if rule.endpoint != "static" for method in sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})]


def test_the_screen_map_lists_every_route(app: Flask) -> None:
    rows = listed()
    missing = [f"{method} {endpoint}" for method, url, endpoint in routes(app) if not any(m == method and url.fullmatch(u) for m, u in rows)]
    assert missing == []


def test_every_url_in_the_screen_map_is_a_route(app: Flask) -> None:
    served = routes(app)
    unknown = [f"{method} {url}" for method, url in listed() if not any(m == method and pattern.fullmatch(url) for m, pattern, _ in served)]
    assert unknown == []


def test_each_route_is_listed_once(app: Flask) -> None:
    rows = listed()
    assert len(rows) == len(set(rows)), sorted({row for row in rows if rows.count(row) > 1})


def test_every_tab_has_its_own_row_with_the_label_the_page_shows(app: Flask) -> None:
    titles = app.jinja_env.get_template("_macros.html").module.tab_titles  # type: ignore[attr-defined]
    with app.test_request_context():
        expected = [[workspace.value.replace("-", " ").capitalize(), titles[tab], url_for(TAB_VIEWS[workspace], request_id=EXAMPLE_ID, tab=tab)] for workspace, tabs in WORKSPACE_TABS.items() for tab in tabs]
    assert [row[:3] for row in table("Workspace tabs")] == expected
    assert all(len(row[3]) > 20 for row in table("Workspace tabs")), "a tab says nothing about what it shows"


def test_the_demo_users_are_those_that_can_sign_in() -> None:
    assert [row[:2] for row in table("Demo users")] == [[username, role.value.capitalize()] for username, role in DEMO_USERS]


def test_the_companies_to_try_are_the_synthetic_customers_with_their_scenarios() -> None:
    world = yaml.safe_load((ROOT / "data" / "synthetic" / "companies.yaml").read_text(encoding="utf-8"))
    customers = [[company["name"], label, company.get("number") or company["cin"], company["scenario"]] for key, label in JURISDICTIONS.items() for company in world[key] if "scenario" in company]
    assert len(customers) == 10
    assert table("Companies to try", RUNNING) == customers


def test_every_make_target_named_exists() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    targets = set(re.findall(r"^([\w-]+):", makefile, re.M))
    named = {document.name: set(re.findall(r"(?:`|^)make ([\w-]+)", text, re.M)) for document, text in DOCUMENTS.items()}  # in code: prose may say "run make from Git Bash"
    assert named["README.md"], "the README names no make target"
    assert {name: sorted(made - targets) for name, made in named.items() if made - targets} == {}


def anchors(document: Path) -> set[str]:
    """What GitHub calls each heading in a link to it."""
    return {re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-") for heading in re.findall(r"^#+ (.+)$", document.read_text(encoding="utf-8"), re.M)}


def test_every_link_leads_somewhere() -> None:
    links = [(document, link) for document, text in DOCUMENTS.items() for link in re.findall(r"\]\(([^)\s]+)\)", text) if not link.startswith("http")]
    assert {document for document, _ in links} >= {README, RUNNING}
    targets = {}
    for document, link in links:
        path, _, anchor = link.partition("#")
        target = (document.parent / path).resolve() if path else document
        assert target.exists(), f"{document.name} links to {link}, which is not there"
        assert not anchor or anchor in anchors(target), f"{document.name} links to {link}, and {target.name} has no such heading"
        targets[target.relative_to(ROOT).as_posix()] = link

    # A file git ignores is on this machine only: whoever reads the README on GitHub finds no page there.
    ignored = subprocess.run(["git", "check-ignore", *targets], cwd=ROOT, capture_output=True, text=True, check=False).stdout.split()
    assert ignored == []


def test_every_path_in_the_layout_exists() -> None:
    layout = table("Layout", README)
    paths = [path for row in layout for path in re.findall(r"`([^`]+)`", row[0]) or [row[0]]]
    assert len(paths) >= len(layout)
    assert [path for path in paths if not (ROOT / path).exists()] == []

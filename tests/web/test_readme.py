"""The README and docs/data-sources.md kept true to the project: the make targets, links and paths they
name all exist, and the command that makes the first admin is one `verikyb` takes."""

import re
import shlex
import subprocess
from pathlib import Path

from verikyb import cli

ROOT = Path(__file__).resolve().parents[2]
README, SOURCES = ROOT / "README.md", ROOT / "docs" / "data-sources.md"


def table(heading: str, document: Path) -> list[list[str]]:
    """The rows of the first table under the heading (any level), each a list of its cells, without
    the header; a cell that is one code span loses its backticks."""
    match = re.search(rf"^#+ {re.escape(heading)}\n(.*?)(?=^#+ |\Z)", document.read_text(encoding="utf-8"), re.M | re.S)
    assert match, f"{document.name} has no heading '{heading}'"
    lines = [line for line in match.group(1).splitlines() if line.startswith("|")]
    assert len(lines) > 2, f"{document.name}: no table under '{heading}'"
    cells = [[cell.strip() for cell in line.strip().strip("|").split(" | ")] for line in lines[2:]]
    return [[cell[1:-1] if re.fullmatch(r"`[^`]+`", cell) else cell for cell in row] for row in cells]


def make_targets(*makefiles: Path) -> set[str]:
    return {target for makefile in makefiles for target in re.findall(r"^([\w-]+):", makefile.read_text(encoding="utf-8"), re.M)}


def targets_named(document: Path) -> set[str]:
    """The make targets a document names, in code: prose may say "run make from Git Bash"."""
    return set(re.findall(r"(?:`|^ *)make ([\w-]+)", document.read_text(encoding="utf-8"), re.M))


def anchors(document: Path) -> set[str]:
    """What GitHub calls each heading in a link to it."""
    return {re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-") for heading in re.findall(r"^#+ (.+)$", document.read_text(encoding="utf-8"), re.M)}


def linked(document: Path) -> set[str]:
    """The project's files a document links to, each checked to be there, with the heading if the
    link names one."""
    links = [link for link in re.findall(r"\]\(([^)\s]+)\)", document.read_text(encoding="utf-8")) if not link.startswith("http")]
    targets = set()
    for link in links:
        path, _, anchor = link.partition("#")
        target = (document.parent / path).resolve() if path else document
        assert target.exists(), f"{document.name} links to {link}, which is not there"
        assert not anchor or anchor in anchors(target), f"{document.name} links to {link}, and {target.name} has no such heading"
        targets.add(target.relative_to(ROOT).as_posix())
    return targets


def test_every_make_target_named_exists() -> None:
    targets, named = make_targets(ROOT / "Makefile"), targets_named(README)

    assert named >= {"run-dev", "run-prod"}
    assert named - targets == set()
    assert targets_named(SOURCES) - targets == set()


def test_every_link_leads_to_a_file_git_holds() -> None:
    """A file git ignores is on this machine only: whoever reads the README on GitHub finds no page there."""
    targets = linked(README) | linked(SOURCES)
    assert "docs/data-sources.md" in targets

    ignored = subprocess.run(["git", "check-ignore", *targets], cwd=ROOT, capture_output=True, text=True, check=False).stdout.split()

    assert ignored == []


def test_every_path_in_the_layout_exists() -> None:
    layout = table("Development", README)
    paths = [path for row in layout for path in re.findall(r"`([^`]+)`", row[0]) or [row[0]]]
    assert len(paths) >= len(layout)
    assert [path for path in paths if not (ROOT / path).exists()] == []


def test_the_first_admin_s_command_is_one_verikyb_takes() -> None:
    [command] = re.findall(r"^ *uv run .*--env-file \S+ verikyb (.+)$", README.read_text(encoding="utf-8"), re.M)

    args = cli._parser().parse_args(shlex.split(command))

    assert (args.command, args.action, args.username) == ("users", "create-admin", "asha")

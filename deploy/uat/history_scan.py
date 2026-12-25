"""Scan approved reachable history in a separately prepared bare repository."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

IMAGE = "zricethezav/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
SHA = r"[a-f0-9]{40}"
REVIEWED = Path(__file__).with_name("history_reviewed.json")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *arguments):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), *arguments], env=env, capture_output=True, text=True, timeout=60, check=False)
    require(result.returncode == 0, "Cannot verify the local bare repository.")
    return result.stdout.strip()


def history_metadata(repo, commit, tree):
    require(re.fullmatch(SHA, commit) and re.fullmatch(SHA, tree), "Invalid approved source identity.")
    require(repo.is_dir() and not repo.is_symlink(), "Expected a separate bare repository.")
    require(git(repo, "rev-parse", "--is-bare-repository") == "true" and git(repo, "rev-parse", "--is-shallow-repository") == "false", "A complete bare repository is required.")
    require(not any((repo / name).exists() for name in ("objects/info/alternates", "info/grafts", ".gitleaksignore", ".gitleaks.toml", "gitleaks.toml")), "Alternate history or scanner overrides are forbidden.")
    require(not any((repo / "objects/pack").glob("*.promisor")), "Partial clone history is forbidden.")
    require(not git(repo, "for-each-ref", "--format=%(refname)", "refs/replace"), "Replacement refs are forbidden.")
    require(git(repo, "cat-file", "-t", commit) == "commit" and git(repo, "rev-parse", commit + "^{tree}") == tree, "Commit or tree differs from approval.")
    objects = git(repo, "rev-list", "--objects", "--missing=print", commit)
    require(bool(objects) and not any(row.startswith("?") for row in objects.splitlines()), "Reachable history objects are incomplete.")
    count = int(git(repo, "rev-list", "--count", commit))
    require(count > 0, "Reachable commit history is empty.")
    return count


def unreviewed(findings, path):
    """Return the location of each finding that is not on the reviewed list. Values are never returned."""
    entries = json.loads(path.read_text(encoding="utf-8"))
    require(all(set(e) == {"reason", "fingerprints"} and e["reason"].strip() and isinstance(e["fingerprints"], list) for e in entries), "Invalid reviewed list.")
    reviewed = {f for e in entries for f in e["fingerprints"]}
    require(all(re.fullmatch(SHA + r":[^:]+:[^:]+:\d+", f) for f in reviewed), "Reviewed entries must name one exact finding.")
    return sorted({f["Fingerprint"] for f in findings} - reviewed)


def scan(repo, commit, tree):
    count = history_metadata(repo, commit, tree)
    require(not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT"), "Use only the local Docker engine.")
    with tempfile.TemporaryDirectory(prefix="verikyb-history-scan-") as temporary:
        work = Path(temporary).resolve()
        out = work / "report"
        out.mkdir()
        config = work / "client"
        config.mkdir()
        env = {**os.environ, "DOCKER_CONFIG": str(config)}
        user = f"{os.getuid()}:{os.getgid()}" if os.name == "posix" else "10001:10001"
        log_opts = "--full-history --diff-merges=separate --root --no-ext-diff --no-textconv " + commit
        name = "verikyb-history-scan-" + uuid.uuid4().hex
        command = [
            "docker",
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--name",
            name,
            "--security-opt",
            "no-new-privileges",
            "--user",
            user,
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
            "-e",
            "HOME=/tmp",
            "-e",
            "GIT_CONFIG_NOSYSTEM=1",
            "-e",
            "GIT_CONFIG_GLOBAL=/dev/null",
            "-e",
            "GIT_NO_LAZY_FETCH=1",
            "-e",
            "GIT_NO_REPLACE_OBJECTS=1",
            "-e",
            "GIT_CONFIG_COUNT=1",
            "-e",
            "GIT_CONFIG_KEY_0=safe.directory",
            "-e",
            "GIT_CONFIG_VALUE_0=/repo",
            "--mount",
            f"type=bind,src={repo.resolve().as_posix()},dst=/repo,readonly",
            "--mount",
            f"type=bind,src={out.as_posix()},dst=/out",
            IMAGE,
            "git",
            "--log-opts=" + log_opts,
            "--redact=100",
            "--no-banner",
            "--no-color",
            "--ignore-gitleaks-allow",
            "--exit-code",
            "10",
            "--report-format",
            "json",
            "--report-path",
            "/out/findings.json",
            "/repo",
        ]
        require("," not in str(repo) and "," not in str(out), "Unsupported mount path.")
        try:
            result = subprocess.run(command, env=env, capture_output=True, timeout=900, check=False)
        except subprocess.SubprocessError:
            subprocess.run(["docker", "rm", "--force", name], env=env, capture_output=True, timeout=30, check=False)
            raise
        require(result.returncode in (0, 10), "History scan failed; no clearance is available.")
        raw = (out / "findings.json").read_bytes()
        findings = json.loads(raw)
        require(isinstance(findings, list) and (result.returncode == 10) == bool(findings), "Invalid scan report.")
        require(history_metadata(repo, commit, tree) == count, "History changed during scanning.")
        new = unreviewed(findings, REVIEWED)
        summary = {
            "schemaVersion": 1,
            "sourceRepository": "APLonly/verikyb",
            "sourceCommit": commit,
            "sourceTree": tree,
            "scope": "reachable-history",
            "reachableCommits": count,
            "scannerImage": IMAGE,
            "findingsCount": len(findings),
            "unreviewedFindings": new,
            "reviewedListSha256": hashlib.sha256(REVIEWED.read_bytes()).hexdigest(),
            "scanExitCode": result.returncode,
            "redactedReportSha256": hashlib.sha256(raw).hexdigest(),
            "scannedAtUtc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        print(json.dumps(summary, indent=2))
        return not new


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bare-repository", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--tree", required=True)
    args = parser.parse_args()
    try:
        if not scan(args.bare_repository, args.commit, args.tree):
            raise SystemExit("Unreviewed history finding; source transfer blocked.")
    except OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError:
        raise SystemExit("History scan incomplete; no clearance issued.") from None

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "uat"
CODE = re.search(r"<<'PY'\n(.*?)\nPY", (ROOT / "sync.sh").read_text(), re.S)[1]
uat = {}
exec(compile(CODE, "sync.sh", "exec"), uat)
SPEC = importlib.util.spec_from_file_location("history_scan", ROOT / "history_scan.py")
history = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(history)


def record(name="Deploy_dev", attempt=1, result="succeeded", state="completed"):
    return {"type": "Stage", "identifier": name, "attempt": attempt, "state": state, "result": result}


def test_latest_success_stage():
    uat["require_completed_stage"]([record(result="failed"), record(attempt=2)], "Deploy_dev")


@pytest.mark.parametrize("records", [[], [record(state="inProgress")], [record(), record(attempt=2, result="failed")], [record(), record()]])
def test_latest_failed_or_ambiguous_stage_blocks_promotion(records):
    with pytest.raises(SystemExit):
        uat["require_completed_stage"](records, "Deploy_dev")


def test_qa_rechecks_uat_completion_and_both_protected_environments(monkeypatch):
    release = {"ciRunId": 7, "cdRunId": "9", "cdDefinitionId": "3", "sourceCommit": "a" * 40, "sourceBranch": "refs/heads/dev", "repositoryId": "repo"}
    calls = []
    timeline = [record()]

    def ado(path, **_):
        if path.endswith("/timeline"):
            return {"records": timeline}
        return {"id": 9, "definition": {"id": 3}, "sourceVersion": release["sourceCommit"], "sourceBranch": release["sourceBranch"], "repository": {"id": "repo"}}

    monkeypatch.setitem(uat, "ado_get", ado)
    monkeypatch.setitem(uat, "validate_ci", lambda *_: None)
    monkeypatch.setitem(uat, "verify_checks", lambda name, lock=False: calls.append((name, lock)))
    with pytest.raises(SystemExit):
        uat["verify_ado"](release, qa=True)
    timeline.append(record("Sync_uat"))
    calls.clear()
    uat["verify_ado"](release, qa=True)
    assert calls == [("verikyb-uat-sync", True), ("verikyb-qa", False)]


@pytest.mark.parametrize("shallow", [False, True])
def test_history_scan_rejects_shallow_and_verifies_commit_tree(tmp_path, monkeypatch, shallow):
    def git(_repo, *args):
        if args[-1] == "--is-bare-repository":
            return "true"
        if args[-1] == "--is-shallow-repository":
            return "true" if shallow else "false"
        if args[0] == "for-each-ref":
            return ""
        if args[0] == "cat-file":
            return "commit"
        if args[0] == "rev-parse":
            return "b" * 40
        return "12"

    monkeypatch.setattr(history, "git", git)
    if shallow:
        with pytest.raises(ValueError, match="complete"):
            history.history_metadata(tmp_path, "a" * 40, "b" * 40)
    else:
        assert history.history_metadata(tmp_path, "a" * 40, "b" * 40) == 12
        with pytest.raises(ValueError, match="differs"):
            history.history_metadata(tmp_path, "a" * 40, "c" * 40)


def test_history_scan_rejects_promisor_pack(tmp_path, monkeypatch):
    pack = tmp_path / "objects/pack"
    pack.mkdir(parents=True)
    (pack / "sample.promisor").touch()
    monkeypatch.setattr(history, "git", lambda _repo, *args: "true" if args[-1] == "--is-bare-repository" else "false")
    with pytest.raises(ValueError, match="Partial clone"):
        history.history_metadata(tmp_path, "a" * 40, "b" * 40)


def test_only_exact_reviewed_history_findings_are_accepted():
    reviewed = [f for entry in json.loads(history.REVIEWED.read_text()) for f in entry["fingerprints"]]
    findings = [{"Fingerprint": f} for f in reviewed]
    new = "a" * 40 + ":azure-pipelines.yml:generic-api-key:79"
    assert history.unreviewed(findings, history.REVIEWED) == []
    assert history.unreviewed([*findings, {"Fingerprint": new}], history.REVIEWED) == [new]


@pytest.mark.parametrize("entry", [{"reason": "", "fingerprints": []}, {"reason": "x", "fingerprints": ["azure-pipelines.yml"]}, {"reason": "x", "fingerprints": ["*"]}])
def test_reviewed_history_list_rejects_broad_or_unexplained_entries(tmp_path, entry):
    path = tmp_path / "reviewed.json"
    path.write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match=r"[Rr]eviewed"):
        history.unreviewed([], path)

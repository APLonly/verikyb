"""Local regression coverage for the advanced CD support tools."""

import ast
import importlib.util
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / "cd" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recovery = load("recovery")
probe = load("database_probe")
NOW = datetime(2026, 12, 23, tzinfo=UTC)
DOMAIN = "example-1234.centralindia.azurecontainerapps.io"


def evidence(mark):
    release = {
        "sourceRepository": "APLonly/verikyb",
        "sourceCommit": mark * 40,
        "sourceTree": "a" * 40,
        "sourceBranch": "refs/heads/dev",
        "ciDefinitionId": 1,
        "ciRunId": 101 if mark == "b" else 102,
        "cdDefinitionId": "3",
        "cdRunId": "200" if mark == "b" else "201",
        "ciStatus": "completed",
        "ciResult": "succeeded",
        "digest": "sha256:" + mark * 64,
        "imageReference": "verikybacrps2026.azurecr.io/verikyb-backend@sha256:" + mark * 64,
    }
    revision = "verikyb-dev--r" + release["cdRunId"]
    receipt = {
        **release,
        "targetApp": "verikyb-dev",
        "status": "succeeded",
        "revision": revision,
        "deploymentVerified": True,
        "runtimeVerified": True,
        "healthVerified": True,
        "healthEndpoint": "/health",
        "releaseSha256": mark * 64,
        "runtimeProbe": {"method": "aca-private-revision-http", "status": "succeeded", "revision": revision, "target": f"https://{revision}.internal.{DOMAIN}/health", **{k: release[k] for k in ("imageReference", "sourceCommit", "cdRunId")}},
    }
    return release, receipt, mark * 64, mark * 64


def inputs():
    previous, current = evidence("b"), evidence("c")
    live = {"targetApp": "verikyb-dev", "revision": current[1]["revision"], "imageReference": current[0]["imageReference"], "internalIngress": True, "minReplicas": 0, "maxReplicas": 1}
    approval = {"approved": True, "approvedBy": "reviewer", "previousReceiptSha256": previous[3], "currentReceiptSha256": current[3], "expiresAtUtc": (NOW + timedelta(hours=1)).isoformat(), "currentSchemaFingerprint": "d" * 64, "targetSchemaFingerprint": "d" * 64, "databaseOwnerApproved": True}
    return previous, current, live, approval


def test_rollback_plan_reuses_verified_ci_and_never_requests_qa():
    previous, current, live, approval = inputs()
    plan = recovery.prepare(previous, current, live, approval, now=NOW)
    assert plan["targetImage"] == previous[0]["imageReference"]
    assert plan["pipelineParameters"] == {"sourceCommit": "b" * 40, "sourceBranch": "refs/heads/dev", "ciRunId": 101, "syncUat": False, "promoteQa": False}
    assert plan["status"] == "review-plan-only"


@pytest.mark.parametrize("case", ["bad-ci", "unverified-http", "wrong-image", "wrong-revision", "public-ingress", "schema-drift", "expired", "unapproved", "changed-receipt"])
def test_rollback_rejects_unsafe_evidence(case):
    previous, current, live, approval = inputs()
    if case == "bad-ci":
        previous[0]["ciResult"] = "failed"
    elif case == "unverified-http":
        previous[1]["runtimeVerified"] = False
    elif case == "wrong-image":
        previous[0]["imageReference"] = "verikybacrps2026.azurecr.io/verikyb-backend:latest"
    elif case == "wrong-revision":
        live["revision"] = "verikyb-dev--another"
    elif case == "public-ingress":
        live["internalIngress"] = False
    elif case == "schema-drift":
        approval["targetSchemaFingerprint"] = "e" * 64
    elif case == "expired":
        approval["expiresAtUtc"] = NOW.isoformat()
    elif case == "unapproved":
        approval["approved"] = False
    else:
        approval["previousReceiptSha256"] = "e" * 64
    with pytest.raises(ValueError, match=r"Successful CI|Verified deployment|Invalid immutable|Live metadata|compatible database|Rollback approval"):
        recovery.prepare(previous, current, live, approval, now=NOW)


@pytest.mark.parametrize("target", ["https://untrusted.example/health", "http://verikyb-dev--r1.internal." + DOMAIN, "https://verikyb-dev--r1.internal." + DOMAIN + "/other"])
def test_private_probe_rejects_untrusted_targets(target):
    with pytest.raises(ValueError, match=r"Unexpected probe URL|Private revision FQDN"):
        probe.endpoint(target, DOMAIN, False)


def test_database_probe_checks_health_auth_and_live_account(monkeypatch):
    calls = []

    def request(_target, _domain, _local, path, token=None, expected=200):
        calls.append((path, token is not None, expected))
        return {"status": "ok"} if path == "/health" else ({"username": "synthetic-1", "active": True} if token else None)

    monkeypatch.setattr(probe, "request", request)
    result = probe.verify("http://api:8000", None, "synthetic-1", "x" * 32, local=True)
    assert result["databaseReadVerified"] is True
    assert result["scope"] == "local-synthetic"
    assert calls == [("/health", False, 200), ("/auth/accounts/synthetic-1", False, 401), ("/auth/accounts/synthetic-1", True, 200)]


@pytest.mark.parametrize("account", [{"username": "other", "active": True}, {"username": "synthetic-1", "active": False}, []])
def test_database_probe_rejects_wrong_or_inactive_account(monkeypatch, account):
    monkeypatch.setattr(probe, "request", lambda _t, _d, _l, path, *_a, **_k: {"status": "ok"} if path == "/health" else account)
    with pytest.raises(ValueError, match="synthetic"):
        probe.verify("http://api:8000", None, "synthetic-1", "x" * 32, local=True)


def test_deployment_summary_and_qa_receipt_preserve_gate(tmp_path, capsys):
    root = Path(__file__).parents[2]
    pipeline = yaml.safe_load((root / "azure-pipelines.backend.yml").read_text())
    release_stage = pipeline["stages"][0]
    helper = next(step["bash"] for step in release_stage["jobs"][0]["steps"] if 'cat > "$RELEASE_DIR/deploy.py"' in step.get("bash", ""))
    program = re.search(r"<<'PY'\n(.*?)\nPY", helper, re.S)[1]
    parsed = ast.parse(program)
    function = next(node for node in parsed.body if isinstance(node, ast.FunctionDef) and node.name == "upload_summary")
    namespace = {}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "summary", "exec"), namespace)
    _, receipt, _, _ = evidence("b")
    namespace["upload_summary"](receipt, tmp_path, "Internal only")
    markdown = (tmp_path / "deployment-summary.md").read_text(encoding="utf-8")
    assert "Private HTTP runtime | Verified" in markdown
    assert "Database-backed runtime | Separate approved probe required" in markdown
    assert "task.uploadsummary" in capsys.readouterr().out
    qa_key = next(key for row in pipeline["stages"] for key in row if "parameters.promoteQa" in key and "parameters.syncUat" in key)
    qa = next(row[qa_key][0] for row in pipeline["stages"] if qa_key in row)
    assert qa["condition"] == "succeeded()"
    assert set(qa["dependsOn"]) == {"Build", "Deploy_dev", "Sync_uat"}
    steps = qa["jobs"][0]["strategy"]["runOnce"]["deploy"]["steps"]
    publish = next(i for i, step in enumerate(steps) if step.get("inputs", {}).get("artifact") == "qa-verified")
    cleanup = next(i for i, step in enumerate(steps) if "terminal" in step.get("displayName", ""))
    assert publish > cleanup
    assert steps[publish].get("condition", "succeeded()") == "succeeded()"
    assert qa["jobs"][0]["environment"] == "verikyb-qa"

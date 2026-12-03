"""Offline build-once provenance tests; no Docker, Azure or network operations."""

import copy
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location("image_evidence", Path(__file__).with_name("image_evidence.py"))
evidence = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evidence)


@pytest.fixture
def context(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    for name in evidence.SOURCE_FILES.values():
        (root / name).write_text("reviewed source input: " + name)
    directory = tmp_path / "build"
    directory.mkdir()
    (directory / "smoke.json").write_text(json.dumps({"health": 200, "docs": 200, "openapi": 200}))
    archive = tmp_path / "image.tar"
    archive.write_bytes(b"synthetic archive fixture, never loaded by Docker")
    environment = {
        "BUILD_REASON": "Manual",
        "BUILD_SOURCEBRANCH": "refs/heads/main",
        "BUILD_REPOSITORY_NAME": "APLonly/verikyb",
        "BUILD_REPOSITORY_ID": "APLonly/verikyb",
        "BUILD_SOURCEVERSION": "a" * 40,
        "BUILD_BUILDID": "120",
        "SYSTEM_DEFINITIONID": "1",
        "CI_DEFINITION_ID": "1",
        "EXPECTED_SUBSCRIPTION": "00000000-0000-0000-0000-000000000001",
        "ACR_NAME": "verikybacrps2026",
        "IMAGE_REPOSITORY": "verikyb-backend",
        "BUILD_SOURCESDIRECTORY": str(root),
        "BUILD_EVIDENCE_DIR": str(directory),
        "IMAGE_ARCHIVE": str(archive),
        "BUILD_IMAGE_TAG": "verikyb-backend:ci-120-1",
        "BUILD_IMAGE_ID": "sha256:" + "b" * 64,
        "BUILD_IMAGE_PLATFORM": "linux/amd64",
        "BUILD_RUNTIME_USER": "10001:10001",
        "CI_IMAGE_DIR": str(tmp_path / "ci-image"),
        "REGISTRY": "verikybacrps2026.azurecr.io",
        "IMAGE_DIGEST": "sha256:" + "c" * 64,
    }
    monkeypatch.setattr(evidence, "_git", lambda _root, revision: "a" * 40 if revision == "HEAD" else "d" * 40)
    monkeypatch.setattr(evidence.subprocess, "check_output", Mock(side_effect=AssertionError("Unexpected process execution")))
    return environment, root, directory, archive


def release_for(value):
    release = {key: value[key] for key in ("sourceRepository", "repositoryId", "sourceCommit", "sourceTree", "sourceBranch", "ciDefinitionId", "ciRunId", "subscriptionId")}
    release.update(ciStatus="completed", ciResult="succeeded", ciReason=value["producerReason"].casefold(), cdRunId="900", qaRequested=False, uatSyncRequested=False)
    return release


def test_create_validate_and_record_same_image(context):
    environment, root, directory, _ = context
    build = evidence.create_build(environment)
    assert evidence.validate_build(environment) == build
    pushed = evidence.record_push(environment)
    assert json.loads((Path(environment["CI_IMAGE_DIR"]) / "ci-image.json").read_text()) == pushed
    assert pushed["buildImageId"] != pushed["digest"]
    release = release_for(pushed)
    checked = evidence.validate_ci_image(pushed, release, root)
    assert checked["imageReference"].endswith("@" + environment["IMAGE_DIGEST"])
    assert set(checked) == {"registry", "imageRepository", "digest", "imageReference", "buildImageId", "ciDockerfileSha256", "ciLockfileSha256"}
    assert "cdRunId" not in checked
    assert release["cdRunId"] == "900"
    assert set(directory.iterdir()) == {directory / "build-image.json", directory / "smoke.json"}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BUILD_REASON", "PullRequest"),
        ("BUILD_REASON", "Schedule"),
        ("BUILD_REASON", "BuildCompletion"),
        ("BUILD_SOURCEBRANCH", "refs/pull/5/merge"),
        ("BUILD_SOURCEBRANCH", "refs/heads/feature/change"),
        ("BUILD_REPOSITORY_NAME", "other/verikyb"),
        ("SYSTEM_DEFINITIONID", "2"),
        ("CI_DEFINITION_ID", ""),
        ("BUILD_BUILDID", "0"),
        ("BUILD_SOURCEVERSION", "e" * 40),
        ("EXPECTED_SUBSCRIPTION", "not-a-subscription"),
        ("ACR_NAME", "otherregistry"),
        ("IMAGE_REPOSITORY", "other-image"),
        ("BUILD_IMAGE_TAG", "latest"),
        ("BUILD_IMAGE_TAG", "verikyb-backend:latest"),
        ("BUILD_IMAGE_TAG", "other-backend:ci-120-1"),
        ("BUILD_IMAGE_TAG", "verikyb-backend:ci-121-1"),
        ("BUILD_IMAGE_TAG", "verikyb-backend:ci-120-0"),
        ("BUILD_IMAGE_TAG", "ci-120-1"),
        ("BUILD_IMAGE_ID", "not-a-digest"),
        ("BUILD_IMAGE_PLATFORM", "linux/arm64"),
        ("BUILD_RUNTIME_USER", "root"),
    ],
)
def test_reject_untrusted_build_context(context, key, value):
    environment, _, _, _ = context
    environment[key] = value
    with pytest.raises(evidence.EvidenceError):
        evidence.create_build(environment)


@pytest.mark.parametrize("reason", ["Manual", "IndividualCI", "BatchedCI"])
def test_accept_trusted_branch_reasons(context, reason):
    environment, _, _, _ = context
    environment["BUILD_REASON"] = reason
    assert evidence.create_build(environment)["producerReason"] == reason


@pytest.mark.parametrize("field", ["health", "docs", "openapi"])
def test_smoke_failure_blocks_build_evidence(context, field):
    environment, _, directory, _ = context
    smoke = {"health": 200, "docs": 200, "openapi": 200}
    smoke[field] = 500
    (directory / "smoke.json").write_text(json.dumps(smoke))
    with pytest.raises(evidence.EvidenceError):
        evidence.create_build(environment)
    assert not (directory / "build-image.json").exists()


@pytest.mark.parametrize("item", ["Dockerfile", "uv.lock", "pyproject.toml", "archive", "smoke"])
def test_publisher_rejects_changed_inputs_before_credentials(context, item):
    environment, root, directory, archive = context
    evidence.create_build(environment)
    if item == "archive":
        archive.write_bytes(b"tampered archive")
    elif item == "smoke":
        (directory / "smoke.json").write_text(json.dumps({"health": 200, "docs": 200, "openapi": 201}))
    else:
        (root / item).write_text("changed source input")
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_build(environment)
    assert not (Path(environment["CI_IMAGE_DIR"]) / "ci-image.json").exists()


@pytest.mark.parametrize(("key", "value"), [("IMAGE_DIGEST", "latest"), ("IMAGE_DIGEST", ""), ("REGISTRY", "other.azurecr.io")])
def test_record_push_rejects_missing_or_wrong_registry_digest(context, key, value):
    environment, _, _, _ = context
    evidence.create_build(environment)
    environment[key] = value
    with pytest.raises(evidence.EvidenceError):
        evidence.record_push(environment)


@pytest.mark.parametrize("field", ["sourceRepository", "repositoryId", "sourceCommit", "sourceTree", "sourceBranch", "ciDefinitionId", "ciRunId", "subscriptionId"])
def test_cd_rejects_wrong_run_source_or_repository(context, field):
    environment, root, _, _ = context
    evidence.create_build(environment)
    pushed = evidence.record_push(environment)
    release = release_for(pushed)
    release[field] = "mismatch"
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_ci_image(pushed, release, root)


@pytest.mark.parametrize(("status", "result"), [("inProgress", "succeeded"), ("completed", "failed"), ("completed", "partiallySucceeded"), (None, None)])
def test_cd_requires_final_successful_ci_api_evidence(context, status, result):
    environment, root, _, _ = context
    evidence.create_build(environment)
    pushed = evidence.record_push(environment)
    release = release_for(pushed)
    release.update(ciStatus=status, ciResult=result)
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_ci_image(pushed, release, root)


@pytest.mark.parametrize("reason", ["pullRequest", "schedule", "", None])
def test_cd_rejects_different_authenticated_producer_reason(context, reason):
    environment, root, _, _ = context
    evidence.create_build(environment)
    pushed = evidence.record_push(environment)
    release = release_for(pushed)
    release["ciReason"] = reason
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_ci_image(pushed, release, root)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kind", "verikyb-build-image"),
        ("schemaVersion", 2),
        ("producerReason", "PullRequest"),
        ("registry", "attacker.azurecr.io"),
        ("digest", "latest"),
        ("imageReference", "verikybacrps2026.azurecr.io/verikyb-backend:latest"),
        ("dockerfileSha256", "0" * 64),
        ("lockfileSha256", "0" * 64),
        ("pyprojectSha256", "0" * 64),
        ("platform", "linux/arm64"),
        ("runtimeUser", "0:0"),
        ("createdAtUtc", "invalid"),
    ],
)
def test_cd_rejects_tampered_image_evidence(context, field, value):
    environment, root, _, _ = context
    evidence.create_build(environment)
    pushed = evidence.record_push(environment)
    release = release_for(pushed)
    pushed[field] = value
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_ci_image(pushed, release, root)


def test_extra_or_missing_evidence_fields_rejected(context):
    environment, root, _, _ = context
    evidence.create_build(environment)
    pushed = evidence.record_push(environment)
    release = release_for(pushed)
    for field in list(pushed):
        candidate = copy.deepcopy(pushed)
        del candidate[field]
        with pytest.raises(evidence.EvidenceError):
            evidence.validate_ci_image(candidate, release, root)
    candidate = dict(pushed, cdRunId="attacker-controlled")
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_ci_image(candidate, release, root)


def test_missing_expired_or_malformed_artifact_has_no_rebuild_fallback(context, tmp_path):
    environment, _, _, _ = context
    with pytest.raises(evidence.EvidenceError):
        evidence.validate_build(environment)
    path = tmp_path / "bad.json"
    for payload in ("", "[]", "null", "{", '{"duplicate":1,"duplicate":2}'):
        path.write_text(payload)
        with pytest.raises(evidence.EvidenceError):
            evidence.read_json(path)


def test_build_and_push_evidence_cannot_be_overwritten(context):
    environment, _, _, _ = context
    evidence.create_build(environment)
    with pytest.raises(evidence.EvidenceError):
        evidence.create_build(environment)
    evidence.record_push(environment)
    with pytest.raises(evidence.EvidenceError):
        evidence.record_push(environment)


def test_publisher_validates_build_again_before_recording_push(context):
    environment, _, _, archive = context
    evidence.create_build(environment)
    archive.unlink()
    with pytest.raises(FileNotFoundError):
        evidence.record_push(environment)

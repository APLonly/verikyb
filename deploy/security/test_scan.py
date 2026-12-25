import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

SPEC = importlib.util.spec_from_file_location("verikyb_scanner", Path(__file__).with_name("scan.py"))
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)


def docker_archive(path, *, tags=None, config_hash=None, duplicate=False):
    data = b'{"os":"linux","architecture":"amd64"}'
    value = config_hash or hashlib.sha256(data).hexdigest()
    name = "blobs/sha256/" + value
    manifest = json.dumps([{"RepoTags": tags or ["review:1"], "Config": name}]).encode()
    with tarfile.open(path, "w") as out:
        for item, content in [("manifest.json", manifest), (name, data)] + ([("manifest.json", manifest)] if duplicate else []):
            member = tarfile.TarInfo(item)
            member.size = len(content)
            out.addfile(member, io.BytesIO(content))
    return "sha256:" + value


def test_scan_identifies_exact_archive(tmp_path):
    archive = tmp_path / "candidate.tar"
    config = docker_archive(archive)
    assert config == scan.archive_config(archive, "review:1", config)


def oci_archive(path, fault=""):
    blobs = {}

    def blob(content, media_type):
        sha = hashlib.sha256(content).hexdigest()
        blobs["blobs/sha256/" + sha] = content
        return {"digest": "sha256:" + sha, "size": len(content), "mediaType": media_type}

    def name(descriptor):
        return "blobs/sha256/" + descriptor["digest"][7:]

    config = blob(b'{"os":"linux","architecture":"amd64"}', scan.OCI_CONFIG)
    layers = [blob(value, "application/vnd.oci.image.layer.v1.tar") for value in (b"one", b"two")]
    legacy = {"Config": name(config), "RepoTags": ["review:1"], "Layers": [name(item) for item in layers]}
    if fault == "different-config":
        legacy["Config"] = name(blob(b'{"os":"linux","architecture":"amd64","other":true}', scan.OCI_CONFIG))
    if fault == "order":
        legacy["Layers"].reverse()
    if fault == "layer-hash":
        blobs[name(layers[0])] = b"bad"
    if fault == "config-size":
        config["size"] += 1
    manifest = {"schemaVersion": 2, "mediaType": scan.OCI_MANIFEST, "config": config, "layers": layers}
    descriptor = blob(json.dumps(manifest).encode(), scan.OCI_MANIFEST)
    if fault == "manifest-size":
        descriptor["size"] += 1
    if fault == "manifest-hash":
        blobs[name(descriptor)] = b"x" * descriptor["size"]
    if fault == "nested-index":
        descriptor["mediaType"] = "application/vnd.oci.image.index.v1+json"
    index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [descriptor] * (2 if fault == "ambiguous" else 1)}
    blobs["index.json"] = json.dumps(index).encode()
    blobs["manifest.json"] = json.dumps([legacy]).encode()
    with tarfile.open(path, "w") as out:
        for key, data in blobs.items():
            entry = tarfile.TarInfo(key)
            entry.size = len(data)
            out.addfile(entry, io.BytesIO(data))
    return descriptor["digest"], config["digest"]


def test_smoke_manifest_identifies_exact_trivy_config(tmp_path):
    archive = tmp_path / "image.tar"
    manifest, config = oci_archive(archive)
    assert manifest != config
    assert scan.archive_config(archive, "review:1", manifest) == config
    assert scan.archive_config(archive, "review:1", config) == config
    with pytest.raises(ValueError, match="tested image"):
        scan.archive_config(archive, "review:1", "sha256:" + "0" * 64)


@pytest.mark.parametrize("fault", ["different-config", "order", "layer-hash", "config-size", "manifest-size", "manifest-hash", "nested-index", "ambiguous"])
def test_reject_unverified_oci_chain(tmp_path, fault):
    archive = tmp_path / "image.tar"
    manifest, config = oci_archive(archive, fault)
    with pytest.raises(ValueError, match="OCI"):
        scan.archive_config(archive, "review:1", manifest)
    with pytest.raises(ValueError, match="OCI"):
        scan.archive_config(archive, "review:1", config)


@pytest.mark.parametrize("build_id", [None, "", "sha256:bad", "sha256:" + "0" * 64])
def test_legacy_archive_requires_tested_image_identity(tmp_path, build_id):
    archive = tmp_path / "image.tar"
    docker_archive(archive)
    with pytest.raises(ValueError, match="image"):
        scan.archive_config(archive, "review:1", build_id)


def test_timed_out_scanner_cleans_its_own_container(monkeypatch):
    calls = []

    def timeout(command, **_):
        calls.append(command)
        raise subprocess.TimeoutExpired("docker", 600)

    monkeypatch.setattr(scan, "run", timeout)
    monkeypatch.setattr(subprocess, "run", lambda command, **_: calls.append(command))
    with pytest.raises(subprocess.TimeoutExpired):
        scan.container(scan.TRIVY, ["--version"], [])
    command, cleanup = calls
    name = command[command.index("--name") + 1]
    assert name.startswith("verikyb-scan-")
    assert cleanup == ["docker", "rm", "--force", name]
    assert command[command.index("--network") + 1] == "none"


@pytest.mark.parametrize("options", [{"tags": ["other:1"]}, {"tags": ["review:1", "extra:1"]}, {"config_hash": "0" * 64}, {"duplicate": True}])
def test_scan_rejects_inconsistent_archive(tmp_path, options):
    archive = tmp_path / "candidate.tar"
    config = docker_archive(archive, **options)
    with pytest.raises(ValueError, match=r"Docker|tag|hash"):
        scan.archive_config(archive, "review:1", config)


@pytest.mark.parametrize(("hours", "accept"), [(0, True), (23, True), (24, True), (25, False), (-1, False)])
def test_database_age(hours, accept):
    now = datetime.now(UTC)
    metadata = {"Version": 2, "UpdatedAt": (now - timedelta(hours=hours)).isoformat()}
    if accept:
        scan.fresh_database(metadata, now)
    else:
        with pytest.raises(ValueError, match="database"):
            scan.fresh_database(metadata, now)


def write_report(root, severity, *, components=1, report_id="expected", language=True):
    inventory = {"bomFormat": "CycloneDX", "components": [{"name": "sample"}] * components, "metadata": {"component": {"properties": [{"name": "aquasecurity:trivy:ImageID", "value": "expected"}]}}}
    os_packages = {"Class": "os-pkgs", "Vulnerabilities": [] if severity is None else [{"VulnerabilityID": "TEST", "PkgName": "sample", "Severity": severity, "privateText": "must stay local"}]}
    report = {"Metadata": {"ImageID": report_id}, "Results": [os_packages] + ([{"Class": "lang-pkgs"}] if language else [])}
    (root / "verikyb.cdx.json").write_text(json.dumps(inventory))
    (root / "trivy.json").write_text(json.dumps(report))


@pytest.mark.parametrize(("severity", "expected"), [(None, True), ("MEDIUM", True), ("HIGH", False), ("CRITICAL", False)])
def test_severity_decision_redacts_unused_fields(tmp_path, severity, expected):
    write_report(tmp_path, severity)
    output = tmp_path / "results"
    output.mkdir()
    result = scan.summarize(tmp_path, output, "review", "expected")
    assert result["passed"] == expected
    assert "must stay local" not in json.dumps(result)
    assert {p.name for p in output.iterdir()} == {"verikyb.cdx.json"}


@pytest.mark.parametrize(("severity", "options"), [(None, {"components": 0}), (None, {"report_id": "different"}), (None, {"language": False}), ("other", {})])
def test_missing_or_malformed_scan_evidence(tmp_path, severity, options):
    write_report(tmp_path, severity, **options)
    with pytest.raises(ValueError, match=r"SBOM|configuration|scans|severity"):
        scan.summarize(tmp_path, tmp_path / "output", "review", "expected")


TODAY = date(2027, 1, 10)
APPROVAL = {"approvedBy": "owner", "approvedOn": "2027-01-01", "reference": "PR 1"}
EXCEPTION = {"id": "CVE-1", "severity": "HIGH", "packages": {"sample": "1.0"}, "reason": "Not reachable.", "owner": "devops", "expiresOn": "2027-01-31"}


def write_exceptions(path, *, approval=APPROVAL, **changes):
    path.write_text(json.dumps({"schemaVersion": 1, "approval": approval, "exceptions": [EXCEPTION | changes]}))
    return path


@pytest.mark.parametrize(("today", "approval", "active"), [(TODAY, APPROVAL, True), (date(2027, 1, 31), APPROVAL, True), (date(2027, 2, 1), APPROVAL, False), (TODAY, None, False)])
def test_exception_needs_approval_and_expires(tmp_path, today, approval, active):
    path = write_exceptions(tmp_path / "exceptions.json", approval=approval)
    assert bool(scan.approved_exceptions(path, today)) == active


@pytest.mark.parametrize("changes", [{"expiresOn": "2027-02-01"}, {"owner": " "}, {"reason": ""}, {"packages": {}}, {"packages": {"sample": ""}}, {"severity": "LOW"}, {"note": "extra"}, {"approval": APPROVAL | {"approvedBy": ""}}, {"approval": APPROVAL | {"approvedOn": "2027-01-11"}}])
def test_reject_invalid_exception(tmp_path, changes):
    with pytest.raises(ValueError, match=r"[Ee]xception"):
        scan.approved_exceptions(write_exceptions(tmp_path / "exceptions.json", **changes), TODAY)


@pytest.mark.parametrize(("change", "passed"), [({}, True), ({"InstalledVersion": "1.1"}, False), ({"PkgName": "other"}, False), ({"VulnerabilityID": "CVE-2"}, False), ({"Severity": "CRITICAL"}, False), ({"FixedVersion": "1.2"}, False)])
def test_exception_covers_only_the_exact_unfixed_finding(tmp_path, monkeypatch, change, passed):
    write_report(tmp_path, None)
    report = json.loads((tmp_path / "trivy.json").read_text())
    report["Results"][0]["Vulnerabilities"] = [{"VulnerabilityID": "CVE-1", "PkgName": "sample", "InstalledVersion": "1.0", "Severity": "HIGH"} | change]
    (tmp_path / "trivy.json").write_text(json.dumps(report))
    output = tmp_path / "results"
    output.mkdir()
    monkeypatch.setattr(scan, "approved_exceptions", lambda *_: {("CVE-1", "sample", "1.0", "HIGH"): date(2027, 1, 31)})
    result = scan.summarize(tmp_path, output, "review", "expected")
    assert (result["passed"], result["accepted"], result["blocking"]) == (passed, int(passed), int(not passed))
    assert len(result["findings"]) == 1


def test_repository_exceptions_are_valid():
    document = json.loads(scan.EXCEPTIONS.read_text(encoding="utf-8"))
    scan.approved_exceptions(scan.EXCEPTIONS, datetime.now(UTC).date())
    assert all("filelock" not in row["packages"] for row in document["exceptions"])


@pytest.mark.parametrize("name", [".env", ".env.production", ".env.local", "nested/.env.production.example", ".ssh/id_rsa", "tracked.tfstate.backup", "../unexpected", "example.key", "operator.tfvars"])
def test_forbidden_tracked_path_is_rejected_before_read(tmp_path, monkeypatch, name):
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    monkeypatch.setattr(scan, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, name.encode() + b"\0"))
    with pytest.raises(ValueError, match=r"tracked|credential"):
        scan.tracked_copy(tmp_path / "snapshot")


def test_tracked_copy_includes_reviewed_environment_selectors(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    destination = tmp_path / "snapshot"
    names = ["azure-pipelines.yml", "src/verikyb/marker", "infra/terraform/environments/dev.tfvars", "infra/terraform/environments/qa.tfvars"]
    for name in names:
        source = root / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("sample")
    monkeypatch.setattr(scan, "ROOT", root)
    monkeypatch.setattr(scan, "run", lambda *_: subprocess.CompletedProcess([], 0, "\0".join([*names, ".env.example", ".env.production.example"]).encode()))
    scan.tracked_copy(destination)
    assert sorted(p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()) == sorted(names)


@pytest.mark.parametrize("mode", ["no-evidence", "wrong-hash", "wrong-id", "changed-archive", "finding", "allowed"])
def test_release_receipt_and_exit_status(tmp_path, monkeypatch, capsys, mode):
    archive = tmp_path / "image.tar"
    manifest, config = oci_archive(archive)
    reports = tmp_path / "reports"
    if mode != "no-evidence":
        (tmp_path / "build-image.json").write_text(json.dumps({"archiveSha256": "different" if mode == "wrong-hash" else scan.digest(archive), "imageTag": "review:1", "buildImageId": "sha256:" + "0" * 64 if mode == "wrong-id" else manifest}))
    for var in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["scan.py", "--archive", str(archive), "--reports", str(reports)])
    monkeypatch.setattr(scan, "infrastructure", lambda *_: {"passed": True, "counts": {}})

    def image(_archive, _work, _reports, expected_config):
        assert mode not in ("no-evidence", "wrong-hash", "wrong-id")
        assert expected_config == config
        if mode == "changed-archive":
            archive.write_bytes(b"modified")
        return {"passed": mode == "allowed", "counts": {} if mode == "allowed" else {"HIGH": 1}, "components": 1, "accepted": 0, "blocking": int(mode != "allowed")}

    monkeypatch.setattr(scan, "scan_archive", image)
    if mode in ("no-evidence", "wrong-hash", "wrong-id", "changed-archive"):
        with pytest.raises((OSError, ValueError), match=r"build-image|[Aa]rchive|tested image"):
            scan.main()
        assert not (reports / "summary.json").exists()
        assert "securityResultsReady" not in capsys.readouterr().out
    else:
        assert scan.main() == (mode == "allowed")
        assert json.loads((reports / "summary.json").read_text())["trivy"]["passed"] == (mode == "allowed")
        assert "securityResultsReady" in capsys.readouterr().out


def test_pipeline_cannot_hand_failed_security_result_to_publisher():
    pipeline = yaml.safe_load((scan.ROOT / "azure-pipelines.yml").read_text())
    assert next(p for p in pipeline["parameters"] if p["name"] == "publishReleaseImage")["default"] is False
    quality = pipeline["stages"][0]["jobs"][0]["steps"]
    assert any("--source-only" in step.get("bash", "") for step in quality)
    assert any("--iac-only" in step.get("bash", "") for step in quality)
    [(expression, stages)] = pipeline["stages"][1].items()
    assert "'PullRequest'" in expression
    jobs = {job["job"]: job for job in stages[0]["jobs"]}
    build = jobs["BuildImage"]["steps"]
    gate = next(i for i, step in enumerate(build) if "--archive" in step.get("bash", ""))
    receipt = next(i for i, step in enumerate(build) if step.get("inputs", {}).get("artifact") == "ci-security")
    handoff = next(i for i, step in enumerate(build) if step.get("inputs", {}).get("artifact") == "ci-image-build")
    assert gate < receipt < handoff
    assert not build[gate].get("continueOnError")
    assert build[handoff].get("condition", "succeeded()") == "succeeded()"
    assert "succeededOrFailed()" in build[receipt]["condition"]
    assert jobs["PublishImage"]["dependsOn"] == "BuildImage"
    assert jobs["PublishImage"]["condition"] == "and(succeeded(), false)"

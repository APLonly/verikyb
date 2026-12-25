"""Offline tests for the credential-free CI image/cache builder."""

import ast
import hashlib
import json
import os
import subprocess
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parent
SOURCE = (HERE / "build_image.sh").read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
COMMIT = "a" * 40
IMAGE_ID = "sha256:" + hashlib.sha256(b"mock image config").hexdigest()


@pytest.fixture
def helper(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=AssertionError("Live commands are forbidden in these tests")))
    monkeypatch.setattr(urllib.request, "build_opener", Mock(side_effect=AssertionError("Live HTTP is forbidden in these tests")))
    namespace = {"__name__": "offline_build_tests"}
    exec(compile(SOURCE, "build_image.sh embedded Python", "exec"), namespace)
    return namespace


def write_cache(directory, payload=b'{"schemaVersion":2,"layers":[]}'):
    digest = hashlib.sha256(payload).hexdigest()
    blob = directory / "blobs" / "sha256" / digest
    blob.parent.mkdir(parents=True)
    blob.write_bytes(payload)
    index = {"schemaVersion": 2, "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": "sha256:" + digest, "size": len(payload)}]}
    (directory / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return index


def test_embedded_python_supports_hosted_agent_python312():
    ast.parse(SOURCE, feature_version=(3, 12))


def test_absent_and_empty_cache_are_misses(helper, tmp_path):
    cache = tmp_path / "cache"
    assert helper["cache_available"](cache) is False
    cache.mkdir()
    assert helper["cache_available"](cache) is False


def test_valid_cache_checks_manifest_hash_and_size(helper, tmp_path):
    cache = tmp_path / "cache"
    write_cache(cache)
    assert helper["cache_available"](cache) is True


@pytest.mark.parametrize("kind", ["missing-index", "malformed-json", "wrong-version", "missing-blob", "wrong-hash", "bad-descriptor"])
def test_malformed_nonempty_cache_is_rejected_without_deletion(helper, tmp_path, kind):
    cache = tmp_path / "cache"
    index = write_cache(cache)
    path = cache / "index.json"
    if kind == "missing-index":
        path.unlink()
    elif kind == "malformed-json":
        path.write_text("not-json", encoding="utf-8")
    elif kind == "wrong-version":
        index["schemaVersion"] = 1
        path.write_text(json.dumps(index), encoding="utf-8")
    elif kind == "missing-blob":
        next((cache / "blobs" / "sha256").iterdir()).unlink()
    elif kind == "wrong-hash":
        blob = next((cache / "blobs" / "sha256").iterdir())
        blob.write_bytes(b"x" * blob.stat().st_size)
    else:
        index["manifests"][0]["digest"] = "../../outside"
        path.write_text(json.dumps(index), encoding="utf-8")
    before = {str(p.relative_to(cache)): p.read_bytes() for p in cache.rglob("*") if p.is_file()}
    with pytest.raises(SystemExit):
        helper["cache_available"](cache)
    assert before == {str(p.relative_to(cache)): p.read_bytes() for p in cache.rglob("*") if p.is_file()}


@pytest.mark.parametrize("hit", [False, True])
def test_build_cache_hit_and_miss_both_build_once_without_skipping_installs(helper, tmp_path, hit):
    args = helper["build_arguments"]("owned-builder", "verikyb-backend:ci-10-1", COMMIT, "1", "10", tmp_path / "cache", tmp_path / "export", hit, tmp_path / "wheels")
    assert args[:3] == ["docker", "buildx", "build"]
    assert args.count("build") == 1
    assert args[args.index("--platform") + 1] == "linux/amd64"
    assert "--load" in args
    assert "--pull" in args
    assert "--cache-to" in args
    assert args[args.index("--cache-to") + 1].endswith(",mode=max")
    assert ("--cache-from" in args) is hit
    assert "--push" not in args
    assert "--network=host" not in args
    assert "org.opencontainers.image.revision=" + COMMIT in args
    assert "org.opencontainers.image.source=https://github.com/APLonly/verikyb" in args
    assert args[args.index("--build-context") + 1] == "dependency_wheels=" + str(tmp_path / "wheels")


def test_scope_rejects_outside_root_and_relative_targets(helper, tmp_path):
    assert helper["scoped_path"](tmp_path / "cache", tmp_path) == tmp_path / "cache"
    for value in (tmp_path, tmp_path.parent / "outside", Path("relative")):
        with pytest.raises(SystemExit):
            helper["scoped_path"](value, tmp_path)


def test_rotation_replaces_only_reviewed_cache_and_preserves_unrelated_files(helper, tmp_path):
    cache, exported = tmp_path / "cache", tmp_path / "fresh-export"
    write_cache(cache)
    new_index = write_cache(exported, b'{"schemaVersion":2,"layers":[],"new":true}')
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("unrelated", encoding="utf-8")
    helper["rotate_cache"](cache, exported, tmp_path)
    assert json.loads((cache / "index.json").read_text()) == new_index
    assert not exported.exists()
    assert unrelated.read_text() == "unrelated"
    assert not list(tmp_path.glob("verikyb-cache-backup-*"))


def test_bad_export_never_replaces_existing_cache(helper, tmp_path):
    cache, exported = tmp_path / "cache", tmp_path / "fresh-export"
    write_cache(cache)
    exported.mkdir()
    (exported / "index.json").write_text("bad", encoding="utf-8")
    before = (cache / "index.json").read_bytes()
    with pytest.raises(SystemExit):
        helper["rotate_cache"](cache, exported, tmp_path)
    assert (cache / "index.json").read_bytes() == before


def configured_main(helper, tmp_path, monkeypatch, cache_hit=False, smoke_failure=False):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    temporary = tmp_path / "agent-temp"
    temporary.mkdir()
    sources = workspace / "s"
    (sources / "deploy" / "ci").mkdir(parents=True)
    (sources / "deploy" / "local").mkdir()
    (sources / "deploy" / "local" / "verify_image.py").touch()
    (sources / "deploy" / "ci" / "image_evidence.py").write_text("# mocked helper", encoding="utf-8")
    cache = workspace / "docker-cache"
    if cache_hit:
        write_cache(cache)
    evidence = workspace / "build"
    wheelhouse = workspace / "wheelhouse"
    wheelhouse.mkdir()
    helper["verify_dependencies"] = Mock()
    values = {
        "BUILD_REASON": "Manual",
        "BUILD_SOURCEBRANCH": "refs/heads/main",
        "BUILD_REPOSITORY_NAME": "APLonly/verikyb",
        "BUILD_SOURCEVERSION": COMMIT,
        "BUILD_BUILDID": "10",
        "SYSTEM_JOBATTEMPT": "1",
        "SYSTEM_DEFINITIONID": "1",
        "CI_DEFINITION_ID": "1",
        "IMAGE_REPOSITORY": "verikyb-backend",
        "BUILD_IMAGE_TAG": "verikyb-backend:ci-10-1",
        "PIPELINE_WORKSPACE": str(workspace),
        "BUILD_CACHE_DIR": str(cache),
        "BUILD_EVIDENCE_DIR": str(evidence),
        "BUILD_WHEELHOUSE_DIR": str(wheelhouse),
        "IMAGE_ARCHIVE": str(evidence / "image.tar"),
        "AGENT_TEMPDIRECTORY": str(temporary),
        "BUILD_SOURCESDIRECTORY": str(sources),
        "DOCKER_CONFIG": "prior-local-test-config",
        "BUILD_IMAGE_ID": "",
        "BUILD_IMAGE_PLATFORM": "",
        "BUILD_RUNTIME_USER": "",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    calls = []

    def fake_command(arguments, timeout=90, capture=True, check=True, show_errors=False):
        assert show_errors == any(str(argument).endswith("verify_image.py") for argument in arguments)
        calls.append(arguments)
        if arguments[:2] == ["git", "rev-parse"]:
            return COMMIT
        if arguments[:3] == ["docker", "buildx", "build"]:
            destination = arguments[arguments.index("--cache-to") + 1].split("dest=", 1)[1].split(",", 1)[0]
            write_cache(Path(destination))
        elif arguments[:3] == ["docker", "image", "inspect"]:
            if arguments[-1] == "{{.Id}}":
                return IMAGE_ID
            return json.dumps({"id": IMAGE_ID, "user": "10001:10001", "os": "linux", "architecture": "amd64", "revision": COMMIT, "source": "https://github.com/APLonly/verikyb", "run": "10", "definition": "1"})
        elif len(arguments) > 3 and arguments[3].endswith("verify_image.py"):
            assert arguments[4:] == ["verikyb-backend:ci-10-1", "--expected-id", IMAGE_ID, "--prepare-database"]
            assert timeout >= 600
            if smoke_failure:
                raise SystemExit("mock unhealthy image")
            return json.dumps({"imageId": IMAGE_ID, "smoke": {"health": 200, "docs": 200, "openapi": 200}})
        elif arguments[:3] == ["docker", "image", "save"]:
            Path(arguments[arguments.index("--output") + 1]).write_bytes(b"mock saved image")
        return "" if capture else 0

    helper["command"] = fake_command
    return calls, cache, evidence, temporary


@pytest.mark.parametrize("cache_hit", [False, True])
def test_full_build_flow_exports_archive_evidence_and_only_own_cleanup(helper, tmp_path, monkeypatch, cache_hit):
    calls, cache, evidence, temporary = configured_main(helper, tmp_path, monkeypatch, cache_hit=cache_hit)
    helper["main"]()
    builds = [c for c in calls if c[:3] == ["docker", "buildx", "build"]]
    assert len(builds) == 1
    assert ("--cache-from" in builds[0]) is cache_hit
    assert json.loads((evidence / "smoke.json").read_text()) == {"health": 200, "docs": 200, "openapi": 200}
    assert (evidence / "image.tar").read_bytes() == b"mock saved image"
    assert helper["cache_available"](cache) is True
    assert len([c for c in calls if len(c) > 3 and c[3].endswith("verify_image.py")]) == 1
    assert not any(c[:2] == ["docker", "run"] for c in calls)
    builders = [c for c in calls if c[:3] == ["docker", "buildx", "create"]]
    assert len(builders) == 1
    assert "docker-container" in builders[0]
    assert "--use" not in builders[0]
    cleanup = [c for c in calls if c[:3] == ["docker", "buildx", "rm"]]
    assert cleanup == [["docker", "buildx", "rm", builders[0][builders[0].index("--name") + 1]]]
    assert not any("prune" in c or "push" in c or c[0] == "az" for c in calls)
    assert list(temporary.iterdir()) == []
    assert not list(cache.parent.glob("verikyb-cache-export-*"))
    assert os.environ["BUILD_IMAGE_ID"] == IMAGE_ID
    assert os.environ["BUILD_IMAGE_PLATFORM"] == "linux/amd64"
    assert os.environ["BUILD_RUNTIME_USER"] == "10001:10001"
    helper["verify_dependencies"].assert_called_once()


def test_failed_smoke_cleans_container_but_never_archives_or_rotates(helper, tmp_path, monkeypatch):
    calls, cache, evidence, temporary = configured_main(helper, tmp_path, monkeypatch, cache_hit=True, smoke_failure=True)
    before = (cache / "index.json").read_bytes()
    with pytest.raises(SystemExit, match="mock unhealthy image"):
        helper["main"]()
    assert len([c for c in calls if len(c) > 3 and c[3].endswith("verify_image.py")]) == 1
    assert not any(c[:2] == ["docker", "run"] for c in calls)
    assert not (evidence / "image.tar").exists()
    assert not (evidence / "smoke.json").exists()
    assert (cache / "index.json").read_bytes() == before
    assert list(temporary.iterdir()) == []
    assert not list(cache.parent.glob("verikyb-cache-export-*"))


@pytest.mark.parametrize("kind", ["missing", "invalid"])
def test_bad_dependency_bundle_prevents_any_docker_operation(helper, tmp_path, monkeypatch, kind):
    calls, _cache, evidence, temporary = configured_main(helper, tmp_path, monkeypatch)
    if kind == "missing":
        Path(os.environ["BUILD_WHEELHOUSE_DIR"]).rmdir()
    else:
        helper["verify_dependencies"] = Mock(side_effect=SystemExit("Invalid dependency bundle"))
    with pytest.raises(SystemExit):
        helper["main"]()
    assert not any(call[0] == "docker" for call in calls)
    assert not evidence.exists()
    assert not list(temporary.iterdir())


def test_failed_offline_build_removes_only_own_builder_and_never_publishes(helper, tmp_path, monkeypatch):
    calls, cache, evidence, temporary = configured_main(helper, tmp_path, monkeypatch, cache_hit=True)
    previous = (cache / "index.json").read_bytes()
    command = helper["command"]

    def fail_install(arguments, **kwargs):
        if arguments[:3] == ["docker", "buildx", "build"]:
            calls.append(arguments)
            raise SystemExit("Offline install rejected incomplete wheel bundle")
        return command(arguments, **kwargs)

    helper["command"] = fail_install
    with pytest.raises(SystemExit, match="incomplete wheel bundle"):
        helper["main"]()
    assert len([call for call in calls if call[:3] == ["docker", "buildx", "rm"]]) == 1
    assert not any(call[:2] == ["docker", "run"] or "create-build" in call for call in calls)
    assert not (evidence / "image.tar").exists()
    assert (cache / "index.json").read_bytes() == previous
    assert not list(temporary.iterdir())
    assert not list(cache.parent.glob("verikyb-cache-export-*"))


@pytest.mark.parametrize("change", [{"BUILD_REASON": "PullRequest"}, {"BUILD_SOURCEBRANCH": "refs/heads/untrusted"}, {"BUILD_REPOSITORY_NAME": "other/repository"}])
def test_untrusted_build_never_runs_commands(helper, monkeypatch, change):
    for key, value in {"BUILD_REASON": "Manual", "BUILD_SOURCEBRANCH": "refs/heads/main", "BUILD_REPOSITORY_NAME": "APLonly/verikyb", **change}.items():
        monkeypatch.setenv(key, value)
    helper["command"] = Mock(side_effect=AssertionError("Commands must not run"))
    with pytest.raises(SystemExit):
        helper["main"]()
    helper["command"].assert_not_called()


@pytest.mark.parametrize("expected", ["", "0", "2", "$(ciDefinitionId)"])
def test_wrong_ci_definition_rejected_before_any_build_commands(helper, tmp_path, monkeypatch, expected):
    configured_main(helper, tmp_path, monkeypatch)
    monkeypatch.setenv("CI_DEFINITION_ID", expected)
    helper["command"] = Mock(side_effect=AssertionError("Commands must not run"))
    with pytest.raises(SystemExit, match="trusted CI definition"):
        helper["main"]()
    helper["command"].assert_not_called()


@pytest.mark.parametrize("report", ["", "[]", "{}", '{"imageId":"other"}', json.dumps({"imageId": IMAGE_ID, "smoke": {"health": 200}}), json.dumps({"imageId": IMAGE_ID, "smoke": {"health": 200, "docs": 401, "openapi": 200}})])
def test_smoke_rejects_missing_or_unverified_receipt(helper, tmp_path, monkeypatch, report):
    configured_main(helper, tmp_path, monkeypatch)
    helper["command"] = Mock(return_value=report)
    with pytest.raises(SystemExit):
        helper["smoke"]("verikyb-backend:ci-10-1", IMAGE_ID)


def test_image_retagged_during_smoke_cannot_be_archived(helper, tmp_path, monkeypatch):
    calls, _cache, evidence, _temporary = configured_main(helper, tmp_path, monkeypatch)
    command = helper["command"]

    def changed_id(arguments, **kwargs):
        if arguments[-1] == "{{.Id}}":
            return "sha256:" + "b" * 64
        return command(arguments, **kwargs)

    helper["command"] = changed_id
    with pytest.raises(SystemExit, match="tag changed"):
        helper["main"]()
    assert not any(c[:3] == ["docker", "image", "save"] for c in calls)
    assert not list(evidence.iterdir())

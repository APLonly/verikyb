"""Offline dependency-bundle tests: no package downloads, Docker or Azure commands."""

import ast
import copy
import hashlib
import importlib.util
import json
import os
import subprocess
import types
from pathlib import Path
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location("prepare_wheelhouse", Path(__file__).with_name("prepare_wheelhouse.py"))
wheelhouse = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wheelhouse)
CHECK_COMPLETENESS = wheelhouse.check_completeness
FILENAME = "example_package-1.2.3-cp314-cp314-manylinux_2_28_x86_64.whl"
PAYLOAD = b"raw wheel bytes: synthetic hash-verification fixture, not installed"
REQUIREMENTS = "example-package==1.2.3 \\\n    --hash=sha256:" + hashlib.sha256(PAYLOAD).hexdigest() + "\n"


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    source = 'version = 1\n[[package]]\nname = "example-package"\nversion = "1.2.3"\nsource = { registry = "https://pypi.org/simple" }\nwheels = [{ url = "https://files.pythonhosted.org/packages/test/'
    source += FILENAME + '", hash = "sha256:' + hashlib.sha256(PAYLOAD).hexdigest() + '", size = ' + str(len(PAYLOAD)) + " }]\n"
    (root / "uv.lock").write_text(source, encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "verikyb"\n', encoding="utf-8")
    directory = tmp_path / "bundle"
    (directory / "wheels").mkdir(parents=True)
    (directory / "requirements.txt").write_text(REQUIREMENTS, encoding="utf-8")
    (directory / "wheels" / FILENAME).write_bytes(PAYLOAD)
    manifest = wheelhouse.metadata(root, REQUIREMENTS)
    manifest["wheels"] = wheelhouse.inspect_wheels(directory, root, REQUIREMENTS)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(wheelhouse.subprocess, "run", Mock(side_effect=AssertionError("Live commands are forbidden")))
    monkeypatch.setattr(wheelhouse, "export_requirements", Mock(return_value=REQUIREMENTS))
    monkeypatch.setattr(wheelhouse, "check_completeness", Mock())
    return root, directory, manifest


def test_script_is_host_python312_compatible():
    ast.parse(Path(wheelhouse.__file__).read_text(encoding="utf-8"), feature_version=(3, 12))


def test_verified_bundle_checks_raw_lock_hashes_and_fresh_export(bundle):
    root, directory, manifest = bundle
    assert wheelhouse.verify(directory, root) == manifest
    wheelhouse.export_requirements.assert_called_once_with(root)
    wheelhouse.subprocess.run.assert_not_called()


def test_requirements_path_can_be_supplied_by_docker_export(bundle, tmp_path):
    root, directory, manifest = bundle
    export = tmp_path / "requirements.txt"
    export.write_text(REQUIREMENTS, encoding="utf-8")
    assert wheelhouse.verify(directory, root, export) == manifest
    wheelhouse.export_requirements.assert_not_called()


@pytest.mark.parametrize("filename", ["example-1.0-py3-none-any.whl", "example-1.0-py2.py3-none-any.whl", "example-1.0-cp314-cp314-manylinux_2_36_x86_64.whl", "example-1.0-cp39-abi3-manylinux2014_x86_64.whl", "example-1.0-cp313-abi3-manylinux_2_28_x86_64.whl"])
def test_compatible_raw_wheel_tags(filename):
    assert wheelhouse.wheel_identity(filename) == ("example", "1.0")


@pytest.mark.parametrize(
    "filename",
    [
        "example-1.0-cp315-cp315-manylinux_2_28_x86_64.whl",
        "example-1.0-cp314t-cp314t-manylinux_2_28_x86_64.whl",
        "example-1.0-cp314-cp314-manylinux_2_39_x86_64.whl",
        "example-1.0-cp314-cp314-manylinux_2_37_x86_64.whl",
        "example-1.0-cp314-cp314-linux_x86_64.whl",
        "example-1.0-cp314-cp314-musllinux_1_2_x86_64.whl",
        "example-1.0-cp314-cp314-manylinux_2_28_aarch64.whl",
        "example-1.0-cp314-cp314-win_amd64.whl",
        "example-1.0-cp314-cp314-macosx_15_0_x86_64.whl",
        "example-1.0-cp313-cp313-manylinux_2_28_x86_64.whl",
        "example-1.0-cp315-abi3-manylinux_2_28_x86_64.whl",
        "example-1.0-py2-none-any.whl",
        "../example.whl",
        "example.tar.gz",
    ],
)
def test_incompatible_or_untrusted_filename_rejected(filename):
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.wheel_identity(filename)


@pytest.mark.parametrize("change", ["lock", "pyproject", "requirements", "target", "uv-version", "kind", "schema", "manifest-type", "extra-manifest-key", "wheel-record", "missing-wheel", "wheel-content", "wheel-size", "extra-file", "extra-directory", "wheel-extra-file"])
def test_invalid_nonempty_cache_fails_without_mutation(bundle, change):
    root, directory, manifest = bundle
    manifest = copy.deepcopy(manifest)
    path = directory / "wheels" / FILENAME
    if change == "lock":
        (root / "uv.lock").write_text((root / "uv.lock").read_text() + "# changed lock\n")
    elif change == "pyproject":
        (root / "pyproject.toml").write_text("changed")
    elif change == "requirements":
        (directory / "requirements.txt").write_text(REQUIREMENTS + "# changed export\n")
    elif change == "target":
        manifest["target"]["maxGlibc"] = "2.39"
    elif change == "uv-version":
        manifest["uvVersion"] = "0.13.0"
    elif change == "kind":
        manifest["kind"] = "arbitrary"
    elif change == "schema":
        manifest["schemaVersion"] = True
    elif change == "manifest-type":
        manifest = []
    elif change == "extra-manifest-key":
        manifest["unknown"] = "unapproved"
    elif change == "wheel-record":
        manifest["wheels"][0]["sha256"] = "a" * 64
    elif change == "missing-wheel":
        path.unlink()
    elif change == "wheel-content":
        path.write_bytes(b"X" * len(PAYLOAD))
    elif change == "wheel-size":
        path.write_bytes(PAYLOAD + b"X")
    elif change == "extra-file":
        (directory / "unexpected").write_text("not allowed")
    elif change == "extra-directory":
        (directory / "unexpected").mkdir()
    elif change == "wheel-extra-file":
        (directory / "wheels" / "unexpected.txt").write_text("not allowed")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    before = {str(item.relative_to(directory)): item.read_bytes() for item in directory.rglob("*") if item.is_file()}
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.verify(directory, root, REQUIREMENTS)
    assert {str(item.relative_to(directory)): item.read_bytes() for item in directory.rglob("*") if item.is_file()} == before


@pytest.mark.parametrize("payload", ['{"schemaVersion":1,"schemaVersion":1}', "", "{malformed", "null"])
def test_malformed_empty_duplicate_or_unexpected_json(bundle, payload):
    root, directory, _ = bundle
    (directory / "manifest.json").write_text(payload)
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.verify(directory, root, REQUIREMENTS)


@pytest.mark.parametrize("replacement", ["https://unapproved.example/simple", "https://user:password@pypi.org/simple"])
def test_unapproved_registry_rejected(bundle, replacement):
    root, _, _ = bundle
    path = root / "uv.lock"
    path.write_text(path.read_text().replace("https://pypi.org/simple", replacement))
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.lock_wheels(root)


@pytest.mark.parametrize("replacement", ["http://files.pythonhosted.org", "https://unapproved.example", "https://user:password@files.pythonhosted.org", "https://files.pythonhosted.org:444"])
def test_unapproved_wheel_origin_rejected(bundle, replacement):
    root, _, _ = bundle
    path = root / "uv.lock"
    path.write_text(path.read_text().replace("https://files.pythonhosted.org", replacement))
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.lock_wheels(root)


@pytest.mark.parametrize("replacement", ["%2e%2e%2fexample.whl", "example%5cwheel.whl", FILENAME + "?token=not-logged", FILENAME + "#hash"])
def test_traversal_or_url_credentials_metadata_rejected(bundle, replacement):
    root, _, _ = bundle
    path = root / "uv.lock"
    path.write_text(path.read_text().replace(FILENAME, replacement))
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.lock_wheels(root)


@pytest.mark.parametrize("requirements", ["", "example>=1.0", "example @ https://unapproved.example/example.whl", "--extra-index-url https://unapproved.example\n", "-e .", "example==1.2.3\n"])
def test_unpinned_sources_or_missing_hashes_rejected(requirements):
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.requirement_pins(requirements)


def linux_prepare(monkeypatch, directory, root):
    with monkeypatch.context() as selected:
        selected.setattr(wheelhouse.sys, "version_info", (3, 14))
        selected.setattr(wheelhouse.sys, "platform", "linux")
        selected.setattr(wheelhouse.platform, "machine", lambda: "x86_64")
        return wheelhouse.prepare(directory, root)


def test_cache_hit_performs_no_pip_download(bundle, monkeypatch):
    root, directory, manifest = bundle
    assert linux_prepare(monkeypatch, directory, root) == manifest
    wheelhouse.subprocess.run.assert_not_called()
    wheelhouse.check_completeness.assert_called_once_with(directory)


def test_invalid_cache_does_not_fall_back_to_network(bundle, monkeypatch):
    root, directory, _ = bundle
    (directory / "wheels" / FILENAME).write_bytes(b"corrupt")
    with pytest.raises(wheelhouse.WheelhouseError):
        linux_prepare(monkeypatch, directory, root)
    wheelhouse.subprocess.run.assert_not_called()
    assert (directory / "wheels" / FILENAME).read_bytes() == b"corrupt"


@pytest.mark.parametrize("initial_empty", [False, True])
def test_cache_miss_uses_bounded_hash_required_target_download(bundle, monkeypatch, tmp_path, initial_empty):
    root, _, expected = bundle
    directory = tmp_path / "new-cache"
    if initial_empty:
        directory.mkdir()
    commands = []

    def download(arguments, timeout):
        commands.append((arguments, timeout))
        (Path(arguments[arguments.index("--dest") + 1]) / FILENAME).write_bytes(PAYLOAD)
        return "not printed"

    monkeypatch.setattr(wheelhouse, "run", download)
    assert linux_prepare(monkeypatch, directory, root) == expected
    assert wheelhouse.verify(directory, root, REQUIREMENTS) == expected
    arguments, timeout = commands[0]
    for flag in ("--isolated", "--require-hashes", "--no-deps", "--only-binary=:all:", "--no-cache-dir"):
        assert flag in arguments
    assert arguments[arguments.index("--python-version") + 1] == "3.14"
    assert arguments[arguments.index("--implementation") + 1] == "cp"
    assert arguments[arguments.index("--timeout") + 1] == "120"
    assert arguments[arguments.index("--retries") + 1] == "5"
    assert arguments[arguments.index("--index-url") + 1] == "https://pypi.org/simple"
    assert timeout == 1200
    assert {arguments[i + 1] for i, argument in enumerate(arguments) if argument == "--platform"} == set(wheelhouse.PLATFORMS)
    assert "manylinux_2_39_x86_64" not in arguments
    assert not list(tmp_path.glob("verikyb-wheelhouse-*"))
    wheelhouse.check_completeness.assert_called_once()


@pytest.mark.parametrize("failure", ["network", "corrupt", "incomplete"])
def test_preparation_failure_cleans_only_owned_temporary_directory(bundle, monkeypatch, tmp_path, failure):
    root, original, _ = bundle
    directory = tmp_path / "failed-cache"

    def download(arguments, timeout):
        if failure == "network":
            raise wheelhouse.WheelhouseError("bounded network failure")
        if failure == "corrupt":
            (Path(arguments[arguments.index("--dest") + 1]) / FILENAME).write_bytes(b"bad download")
        return ""

    monkeypatch.setattr(wheelhouse, "run", download)
    with pytest.raises(wheelhouse.WheelhouseError):
        linux_prepare(monkeypatch, directory, root)
    assert not directory.exists()
    assert not list(tmp_path.glob("verikyb-wheelhouse-*"))
    assert (original / "wheels" / FILENAME).read_bytes() == PAYLOAD


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("pip", 1800), OSError("secret-looking proxy details"), None])
def test_command_errors_are_static_and_do_not_expose_process_output(monkeypatch, error):
    process = Mock(return_value=subprocess.CompletedProcess(["pip"], 1, stdout="private proxy URL", stderr="private proxy URL"))
    if error is not None:
        process.side_effect = error
    monkeypatch.setattr(wheelhouse.subprocess, "run", process)
    with pytest.raises(wheelhouse.WheelhouseError) as caught:
        wheelhouse.run(["pip"], timeout=1)
    assert "private" not in str(caught.value)
    assert "secret-looking" not in str(caught.value)


def test_export_is_locked_offline_and_pinned_uv(monkeypatch, tmp_path):
    commands = []

    def run(arguments):
        commands.append(arguments)
        return "uv 0.12.5 (test)\n" if arguments == ["uv", "--version"] else REQUIREMENTS

    monkeypatch.setattr(wheelhouse, "run", run)
    assert wheelhouse.export_requirements(tmp_path) == REQUIREMENTS
    for argument in ("--locked", "--offline", "--no-dev", "--no-emit-project", "--no-header"):
        assert argument in commands[-1]


def test_wrong_uv_version_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(wheelhouse, "run", lambda _arguments: "uv 0.13.0")
    with pytest.raises(wheelhouse.WheelhouseError, match=r"0\.12\.5"):
        wheelhouse.export_requirements(tmp_path)


@pytest.mark.parametrize("success", [False, True])
def test_completeness_resolution_is_local_hash_required_and_bounded(bundle, monkeypatch, success):
    _, directory, _ = bundle
    commands = []

    def resolve(arguments, timeout):
        commands.append((arguments, timeout))
        if not success:
            raise wheelhouse.WheelhouseError("A required target wheel is missing")
        return ""

    monkeypatch.setattr(wheelhouse, "run", resolve)
    if success:
        CHECK_COMPLETENESS(directory)
    else:
        with pytest.raises(wheelhouse.WheelhouseError):
            CHECK_COMPLETENESS(directory)
    arguments, timeout = commands[0]
    for flag in ("--no-index", "--find-links", "--require-hashes", "--no-deps", "--only-binary=:all:", "--no-cache-dir"):
        assert flag in arguments
    assert "--index-url" not in arguments
    assert timeout == 180
    assert not list(directory.parent.glob("verikyb-wheel-coverage-*"))


def test_incomplete_cache_cannot_hide_missing_wheel_by_rewriting_manifest(bundle, monkeypatch):
    root, directory, _ = bundle
    second = "second_package-1.0-py3-none-any.whl"
    second_hash = hashlib.sha256(b"second wheel").hexdigest()
    lock = root / "uv.lock"
    lock.write_text(lock.read_text() + '\n[[package]]\nname = "second-package"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\nwheels = [{ url = "https://files.pythonhosted.org/packages/test/' + second + '", hash = "sha256:' + second_hash + '", size = 12 }]\n')
    requirements = REQUIREMENTS + "second-package==1.0 \\\n    --hash=sha256:" + second_hash + "\n"
    (directory / "requirements.txt").write_text(requirements)
    (directory / "wheels" / second).write_bytes(b"second wheel")
    (directory / "wheels" / FILENAME).unlink()
    manifest = wheelhouse.metadata(root, requirements)
    manifest["wheels"] = wheelhouse.inspect_wheels(directory, root, requirements)
    (directory / "manifest.json").write_text(json.dumps(manifest))
    # Content verification alone can see a self-consistent subset. Preparation
    # additionally resolves every fresh requirement offline before caching it.
    assert wheelhouse.verify(directory, root, requirements) == manifest
    monkeypatch.setattr(wheelhouse, "export_requirements", Mock(return_value=requirements))
    monkeypatch.setattr(wheelhouse, "check_completeness", CHECK_COMPLETENESS)
    calls = []

    def local_resolution(arguments, timeout):
        calls.append(arguments)
        assert "--no-index" in arguments
        assert "--index-url" not in arguments
        assert not (Path(arguments[arguments.index("--find-links") + 1]) / FILENAME).exists()
        raise wheelhouse.WheelhouseError("A required target wheel is missing")

    monkeypatch.setattr(wheelhouse, "run", local_resolution)
    with pytest.raises(wheelhouse.WheelhouseError):
        linux_prepare(monkeypatch, directory, root)
    assert len(calls) == 1
    wheelhouse.subprocess.run.assert_not_called()


def test_completeness_failure_blocks_cache_miss_publication(bundle, monkeypatch, tmp_path):
    root, _, _ = bundle
    destination = tmp_path / "new-cache"

    def download(arguments, timeout):
        (Path(arguments[arguments.index("--dest") + 1]) / FILENAME).write_bytes(PAYLOAD)
        return ""

    monkeypatch.setattr(wheelhouse, "run", download)
    monkeypatch.setattr(wheelhouse, "check_completeness", Mock(side_effect=wheelhouse.WheelhouseError("incomplete")))
    with pytest.raises(wheelhouse.WheelhouseError):
        linux_prepare(monkeypatch, destination, root)
    assert not destination.exists()
    assert not list(tmp_path.glob("verikyb-wheelhouse-*"))


def test_non_cpython_preparation_is_rejected(bundle, monkeypatch):
    root, directory, _ = bundle
    with monkeypatch.context() as selected:
        selected.setattr(wheelhouse.sys, "implementation", types.SimpleNamespace(name="pypy"))
        with pytest.raises(wheelhouse.WheelhouseError, match="CPython"):
            linux_prepare(monkeypatch, directory, root)


def test_pip_configuration_is_disabled_without_logging_environment(monkeypatch):
    process = Mock(return_value=subprocess.CompletedProcess(["pip"], 0, stdout="ok", stderr=""))
    monkeypatch.setattr(wheelhouse.subprocess, "run", process)
    assert wheelhouse.run(["pip"]) == "ok"
    assert process.call_args.kwargs["env"]["PIP_CONFIG_FILE"] == os.devnull
    assert process.call_args.kwargs["env"]["PIP_NO_INPUT"] == "1"


def test_relative_bundle_path_is_rejected(bundle):
    root, _, _ = bundle
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.verify(Path("relative-cache"), root, REQUIREMENTS)


@pytest.mark.parametrize("entry", ["bundle", "wheels", "requirements.txt", "manifest.json", FILENAME])
def test_symlink_rejection_is_exercised_without_platform_symlink_permissions(bundle, monkeypatch, entry):
    root, directory, _ = bundle
    target = directory if entry == "bundle" else directory / "wheels" / FILENAME if entry == FILENAME else directory / entry
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == target)
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.verify(directory, root, REQUIREMENTS)


def test_symlinked_bundle_is_rejected(bundle, tmp_path):
    root, directory, _ = bundle
    link = tmp_path / "linked-bundle"
    try:
        link.symlink_to(directory, target_is_directory=True)
    except (OSError, NotImplementedError) as _error:
        pytest.skip("Creating symlinks requires platform permissions")
    with pytest.raises(wheelhouse.WheelhouseError):
        wheelhouse.verify(link, root, REQUIREMENTS)

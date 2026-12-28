"""Offline CI/CD contracts; no Azure, Docker, Git or real network operations.

Expression evaluation covers the subset used by this YAML, not Azure DevOps'
server compiler. Run IDs, source hashes and tokens below are synthetic fixtures.
"""

import ast
import copy
import io
import json
import re
import shlex
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
TREE = "b" * 40
REPOSITORY = "APLonly/verikyb"


def document(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def shell_blocks(value):
    for item in walk(value):
        for key in ("bash", "script", "inlineScript"):
            if isinstance(item.get(key), str):
                yield item[key]


def python_blocks(value):
    for shell in shell_blocks(value):
        yield from re.findall(r"<<'PY'\n(.*?)\nPY", shell, re.DOTALL)


def ci_release_stage(ci):
    wrapper = next(stage for stage in ci["stages"] if any(key.startswith("${{ if ") for key in stage))
    expression = next(iter(wrapper))
    return expression, wrapper[expression][0]


def evaluate_release_gate(expression, publish, reason, branch):
    expression = expression.removeprefix("${{ if ").removesuffix(" }}")
    expression = re.sub(r"\band\(", "all_of(", expression)
    expression = re.sub(r"\bor\(", "any_of(", expression)
    variables = {"Build.Reason": reason, "Build.SourceBranch": branch}
    functions = {"eq": lambda left, right: left == right, "ne": lambda left, right: left != right, "all_of": lambda *args: all(args), "any_of": lambda *args: any(args)}

    def interpret(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in ("true", "false"):
            return node.id == "true"
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "parameters" and node.attr == "publishReleaseImage":
            return publish
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "variables" and isinstance(node.slice, ast.Constant):
            return variables[node.slice.value]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions and not node.keywords:
            return functions[node.func.id](*(interpret(argument) for argument in node.args))
        raise AssertionError("Unexpected publishing expression; update the contract review.")

    return interpret(ast.parse(expression, mode="eval").body)


def gate_namespace():
    source = next(block for block in python_blocks(document("azure-pipelines.backend.yml")) if "def validate_ci(" in block)
    namespace = {"__name__": "offline_contract_test"}
    exec(compile(source, "CD exact-CI gate", "exec"), namespace)
    return namespace


def valid_run():
    return {"id": 123, "definition": {"id": 1}, "status": "completed", "result": "succeeded", "sourceVersion": COMMIT, "sourceBranch": "refs/heads/main", "repository": {"id": REPOSITORY}, "reason": "IndividualCI"}


def test_existing_ci_checks_triggers_and_result_publishing_remain():
    ci = document("azure-pipelines.yml")
    assert ci["trigger"]["branches"]["include"] == ["dev", "main"]
    assert ci["pr"]["branches"]["include"] == ["dev", "main"]
    assert ci["pool"]["vmImage"] == "ubuntu-24.04"
    quality = next(stage for stage in ci["stages"] if stage.get("stage") == "Checks")["jobs"][0]
    steps = quality["steps"]
    python = next(step for step in steps if step.get("task") == "UsePythonVersion@0")
    assert python["inputs"] == {"versionSpec": "3.14", "architecture": "x64"}
    scripts = [step["script"] for step in steps if "script" in step]
    required = ["python -m pip install uv==0.12.5", 'uv sync --locked --python "$(selectPython.pythonLocation)/bin/python"', "uv run --no-sync ruff check .", "uv run --no-sync ruff format --check .", "uv run --no-sync mypy", "uv run --no-sync pytest"]
    assert [scripts.index(command) for command in required] == sorted(scripts.index(command) for command in required)
    assert any("pytest" in script and "deploy/ci" in script and "deploy/azure" in script for script in scripts)
    pytest_step = next(step for step in steps if step.get("script") == "uv run --no-sync pytest")
    assert pytest_step["env"]["PYTEST_ADDOPTS"] == "--junitxml=$(Common.TestResultsDirectory)/pytest.xml"
    publishers = [step for step in steps if step.get("task") == "PublishTestResults@2"]
    assert len(publishers) >= 2
    assert any(step["inputs"]["testResultsFiles"] == "pytest.xml" for step in publishers)
    for step in publishers:
        assert step["condition"] == "succeededOrFailed()"
        assert step["inputs"]["testResultsFormat"] == "JUnit"
        assert step["inputs"]["failTaskOnFailedTests"] is True
    for step in steps:
        if step.get("script") in required:
            assert step.get("condition") in (None, "succeeded()")
            assert step.get("continueOnError", False) is False


@pytest.mark.parametrize("publish", [False, True])
@pytest.mark.parametrize("reason", ["Manual", "IndividualCI", "BatchedCI", "PullRequest"])
@pytest.mark.parametrize("branch", ["refs/heads/main", "refs/heads/dev", "refs/heads/feature/untrusted", "refs/pull/1/merge"])
def test_publishing_compiles_out_for_default_pr_and_untrusted_branch(publish, reason, branch):
    ci = document("azure-pipelines.yml")
    parameter = next(item for item in ci["parameters"] if item["name"] == "publishReleaseImage")
    assert parameter["type"] == "boolean"
    assert parameter["default"] is False
    expression, stage = ci_release_stage(ci)
    enabled = evaluate_release_gate(expression, publish, reason, branch)
    assert enabled is (publish and reason != "PullRequest" and branch in ("refs/heads/main", "refs/heads/dev"))
    if not enabled:
        plan = [item for item in ci["stages"] if "stage" in item]
        assert not any(item.get("task") == "AzureCLI@2" for item in walk(plan))
        assert not any(item.get("job") == "PrepareDependencies" for item in walk(plan))
        assert not any("prepare_wheelhouse.py prepare" in shell for shell in shell_blocks(plan))
    else:
        assert stage["stage"] == "Release_image"


def test_build_and_application_checks_are_isolated_from_publisher_credentials():
    ci = document("azure-pipelines.yml")
    _, stage = ci_release_stage(ci)
    assert stage["dependsOn"] == "Checks"
    assert stage["condition"] == "succeeded()"
    jobs = {job["job"]: job for job in stage["jobs"]}
    seed, build, publisher = jobs["PrepareDependencies"], jobs["BuildImage"], jobs["PublishImage"]
    assert build["dependsOn"] == "PrepareDependencies"
    assert build["condition"] == "succeeded()"
    assert publisher["dependsOn"] == "BuildImage"
    assert publisher["condition"] == "succeeded()"
    for job in (seed, build):
        assert not any(item.get("task") == "AzureCLI@2" for item in walk(job))
        assert not any("azureSubscription" in item for item in walk(job))
    azure = [item for item in walk(publisher) if item.get("task") == "AzureCLI@2"]
    assert len(azure) == 1
    connection = azure[0]["inputs"]["azureSubscription"]
    assert connection == "verikyb-acr-push-wif"
    assert connection == "verikyb-acr-push-wif"
    assert azure[0]["inputs"]["addSpnToEnvironment"] is False
    assert azure[0]["inputs"]["visibleAzLogin"] is False
    assert any(step.get("download") == "current" and step.get("artifact") == "ci-image-build" for step in publisher["steps"])
    scripts = "\n".join(shell_blocks(publisher))
    assert "validate-build" in scripts
    assert "docker load --input" in scripts
    assert "docker run" not in scripts
    assert "docker build" not in scripts
    assert "uv sync" not in scripts
    for job in jobs.values():
        checkout = next(step for step in job["steps"] if step.get("checkout") == "self")
        assert checkout["persistCredentials"] is False
    assert any(step.get("task") == "PublishPipelineArtifact@1" and step["inputs"]["artifact"] == "ci-image" for step in publisher["steps"])


def test_host_and_docker_caches_are_separate_optional_accelerators():
    ci = document("azure-pipelines.yml")
    quality = ci["stages"][0]["jobs"][0]
    host_cache = next(step for step in quality["steps"] if step.get("task") == "Cache@2")
    assert host_cache["inputs"]["path"] == "$(UV_CACHE_DIR)"
    for required in ("$(Agent.OS)", "$(Agent.OSArchitecture)", "uv-0.12.5", "$(selectPython.pythonLocation)", "uv.lock"):
        assert required in host_cache["inputs"]["key"]
    _, stage = ci_release_stage(ci)
    build = next(job for job in stage["jobs"] if job["job"] == "BuildImage")
    docker_cache = next(step for step in build["steps"] if step.get("task") == "Cache@2")
    assert docker_cache["inputs"]["path"] != host_cache["inputs"]["path"]
    assert '"$(Build.SourceVersion)"' in docker_cache["inputs"]["key"]
    assert "$(Build.SourceVersion)" not in docker_cache["inputs"]["restoreKeys"]
    for dependency_input in ("Dockerfile", "pyproject.toml", "uv.lock", "README.md"):
        assert dependency_input in docker_cache["inputs"]["key"]
        assert dependency_input in docker_cache["inputs"]["restoreKeys"]
    build_step = next(step for step in build["steps"] if "build_image.sh" in step.get("bash", ""))
    assert build_step.get("condition") in (None, "succeeded()")
    assert "UV_NO_CACHE=1" in (ROOT / "Dockerfile").read_text()


def test_dependency_seed_is_complete_verified_and_saved_before_docker_job():
    ci = document("azure-pipelines.yml")
    _, stage = ci_release_stage(ci)
    seed, build, publisher = stage["jobs"]
    assert [job["job"] for job in stage["jobs"]] == ["PrepareDependencies", "BuildImage", "PublishImage"]
    assert seed.get("dependsOn") is None
    assert seed.get("condition") in (None, "succeeded()")
    steps = seed["steps"]
    selected = next(step for step in steps if step.get("task") == "UsePythonVersion@0")
    assert selected["name"] == "seedPython"
    assert selected["inputs"] == {"versionSpec": "3.14", "architecture": "x64"}
    assert any(step.get("script") == "python -m pip install uv==0.12.5" for step in steps)
    cache = next(step for step in steps if step.get("task") == "Cache@2")
    assert cache["inputs"]["path"] == "$(Pipeline.Workspace)/wheelhouse"
    assert cache["inputs"].get("restoreKeys") is None
    for required in ('"wheelhouse-v1"', "$(Agent.OS)", "$(Agent.OSArchitecture)", '"linux-amd64-cp314-bookworm-uv0125"', "uv.lock", "pyproject.toml", "deploy/ci/prepare_wheelhouse.py"):
        assert required in cache["inputs"]["key"]
    assert "$(Build.SourceVersion)" not in cache["inputs"]["key"]
    prepare = next(step for step in steps if "prepare_wheelhouse.py prepare" in step.get("bash", ""))
    assert prepare["bash"] == '"$(seedPython.pythonLocation)/bin/python" -I -B deploy/ci/prepare_wheelhouse.py prepare --directory "$WHEELHOUSE_DIR"'
    assert prepare.get("condition") in (None, "succeeded()")
    assert prepare.get("continueOnError", False) is False
    assert prepare["env"] == {"WHEELHOUSE_DIR": "$(Pipeline.Workspace)/wheelhouse", "UV_HTTP_CONNECT_TIMEOUT": "60", "UV_HTTP_TIMEOUT": "120", "UV_HTTP_RETRIES": "5"}
    handoff = next(step for step in steps if step.get("task") == "PublishPipelineArtifact@1")
    assert steps.index(cache) < steps.index(prepare) < steps.index(handoff)
    assert handoff.get("condition") in (None, "succeeded()")
    assert handoff["inputs"] == {"targetPath": "$(Pipeline.Workspace)/wheelhouse", "artifact": "ci-dependency-seed"}
    download = next(step for step in build["steps"] if step.get("artifact") == "ci-dependency-seed")
    build_step = next(step for step in build["steps"] if "build_image.sh" in step.get("bash", ""))
    assert download["download"] == "current"
    assert build["steps"].index(download) < build["steps"].index(build_step)
    assert build_step["env"]["BUILD_WHEELHOUSE_DIR"] == "$(Pipeline.Workspace)/ci-dependency-seed"
    assert not any(step.get("artifact") == "ci-dependency-seed" for step in publisher["steps"])


def test_docker_dependency_install_cannot_fall_back_to_network():
    dockerfile = (ROOT / "Dockerfile").read_text()
    offline_runs = [line for line in dockerfile.splitlines() if line.startswith("RUN --network=none")]
    assert len(offline_runs) >= 2
    assert "--offline" in dockerfile
    assert "--mount=type=bind,from=dependency_wheels,target=/bundle" in dockerfile
    assert "--require-hashes" in dockerfile
    assert "--only-binary=:all:" in dockerfile
    assert "--no-index" in dockerfile
    assert "--find-links=/bundle/wheels" in dockerfile
    build_script = (ROOT / "deploy/ci/build_image.sh").read_text()
    assert '"--build-context"' in build_script
    assert '"BUILD_WHEELHOUSE_DIR"' in build_script


def test_smoke_runs_the_image_with_the_demo_records_it_ships():
    dockerfile = (ROOT / "Dockerfile").read_text()
    production, demo = dockerfile.split("FROM runtime AS demo\n")
    assert "COPY data/fixtures/ ./data/fixtures/" in demo
    assert "data/fixtures" not in production  # production never holds the demo's records
    assert "!data/fixtures/**" in (ROOT / ".dockerignore").read_text().splitlines()
    # A mount here would hide records missing from the image, which then cannot start in Azure.
    api = document("deploy/local/compose.yaml")["services"]["api"]
    assert not any("/app" in str(volume).replace("/home/app", "") for volume in api["volumes"])


def test_cd_downloads_only_the_selected_ci_run_after_authenticating_it():
    cd = document("azure-pipelines.backend.yml")
    assert cd["trigger"] == cd["pr"] == "none"
    steps = cd["stages"][0]["jobs"][0]["steps"]
    gate_index = next(index for index, step in enumerate(steps) if "def validate_ci(" in step.get("bash", ""))
    download_index = next(index for index, step in enumerate(steps) if step.get("task") == "DownloadPipelineArtifact@2")
    bind_index = next(index for index, step in enumerate(steps) if "validate_ci_image" in step.get("bash", ""))
    registry_index = next(index for index, step in enumerate(steps) if step.get("task") == "AzureCLI@2")
    assert gate_index < download_index < bind_index < registry_index
    download = steps[download_index]["inputs"]
    assert download["buildType"] == download["buildVersionToDownload"] == "specific"
    assert download["definition"] == "$(ciDefinitionId)"
    assert download["pipelineId"] == "${{ parameters.ciRunId }}"
    assert download["project"] == "$(System.TeamProjectId)"
    assert download["artifactName"] == "ci-image"
    assert download.get("allowFailedBuilds", False) in (False, "false")
    assert download.get("allowPartiallySucceededBuilds", False) in (False, "false")
    registry_script = steps[registry_index]["inputs"]["inlineScript"]
    assert '--image "${IMAGE_REPOSITORY}@${digest}"' in registry_script
    assert '[[ "$observed" == "$digest" ]]' in registry_script


def shell_command_tokens(script):
    """Tokenize commands while excluding generated/embedded Python heredoc bodies."""
    body = []
    heredoc = None
    for line in script.splitlines():
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        marker = re.search(r"<<['\"]?(\w+)['\"]?", line)
        body.append(line if marker is None else line[: marker.start()])
        if marker:
            heredoc = marker.group(1)
    lexer = shlex.shlex("\n".join(body), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    return list(lexer)


def test_cd_has_no_application_build_dependency_install_or_image_push_commands():
    cd = document("azure-pipelines.backend.yml")
    for shell in shell_blocks(cd):
        tokens = shell_command_tokens(shell)
        for index, token in enumerate(tokens):
            following = tokens[index + 1 : index + 4]
            if token == "docker":
                assert not following or following[0] not in ("build", "push")
                assert following[:2] != ["buildx", "build"]
            if token == "uv":
                assert not following or following[0] != "sync"
    # Generated deployment Python must not hide the same operations in argv lists.
    for source in python_blocks(cd):
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.List, ast.Tuple)):
                values = [item.value for item in node.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)]
                assert values[:2] not in (["docker", "build"], ["docker", "push"], ["uv", "sync"])
                assert values[:3] != ["docker", "buildx", "build"]


def test_exact_ci_gate_accepts_only_matching_successful_branch_ci():
    gate_namespace()["validate_ci"](valid_run(), 1, COMMIT, "refs/heads/main", REPOSITORY)


@pytest.mark.parametrize(
    ("field", "value"),
    [("status", "inProgress"), ("status", None), ("result", "failed"), ("result", "partiallySucceeded"), ("result", "canceled"), ("definition.id", 2), ("sourceVersion", "c" * 40), ("sourceBranch", "refs/heads/dev"), ("repository.id", "untrusted/repository"), ("reason", "PullRequest")],
)
def test_exact_ci_gate_rejects_failed_untrusted_and_mismatched_runs(field, value):
    run = copy.deepcopy(valid_run())
    target = run
    parts = field.split(".")
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value
    with pytest.raises(SystemExit):
        gate_namespace()["validate_ci"](run, 1, COMMIT, "refs/heads/main", REPOSITORY)


@pytest.fixture
def cd_gate_environment(monkeypatch, tmp_path):
    values = {
        "BUILD_REASON": "Manual",
        "SYNC_UAT": "false",
        "PROMOTE_QA": "false",
        "BUILD_SOURCEBRANCH": "refs/heads/main",
        "CI_RUN_ID": "123",
        "CI_DEFINITION_ID": "1",
        "EXPECTED_SUBSCRIPTION": "00000000-0000-0000-0000-000000000001",
        "BUILD_SOURCEVERSION": COMMIT,
        "BUILD_REPOSITORY_NAME": REPOSITORY,
        "BUILD_REPOSITORY_ID": REPOSITORY,
        "SYSTEM_COLLECTIONURI": "https://dev.azure.com/offline-test/",
        "SYSTEM_TEAMPROJECTID": "00000000-0000-0000-0000-000000000002",
        "ADO_TOKEN": "offline-test-token",
        "BUILD_BUILDID": "456",
        "SYSTEM_DEFINITIONID": "3",
        "RELEASE_DIR": str(tmp_path / "release"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


IMAGE_ARTIFACT = {"name": "ci-image", "resource": {"type": "PipelineArtifact"}}


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ([IMAGE_ARTIFACT], None),
        ({"count": 1, "value": [IMAGE_ARTIFACT]}, None),
        ({"count": 0, "value": []}, "has no ci-image artifact"),
        ([{"name": "ci-image-build"}], "has no ci-image artifact"),
        ([{"name": "CI-IMAGE"}], "has no ci-image artifact"),
        ({"count": 2, "value": [IMAGE_ARTIFACT]}, "Malformed artifact-list"),
        ({"value": None}, "Malformed artifact-list"),
        ({"value": [None]}, "Malformed artifact-list"),
        ([{"name": ""}], "Malformed artifact-list"),
        (None, "Malformed artifact-list"),
        ([IMAGE_ARTIFACT, IMAGE_ARTIFACT], "ambiguous ci-image artifacts"),
        ([{"name": "ci-image", "resource": {"type": "Container"}}], "invalid ci-image artifact type"),
        ([{"name": "ci-image"}], "invalid ci-image artifact type"),
    ],
)
def test_ci_image_artifact_metadata_fails_closed(response, message):
    validate = gate_namespace()["validate_image_artifact"]
    if message is None:
        validate(response, 123)
    else:
        with pytest.raises(SystemExit, match=message):
            validate(response, 123)


@pytest.mark.parametrize(
    ("returned_id", "artifact_result", "message"),
    [
        (123, "present", None),
        (999, "present", "different run"),
        (123, "missing", "CI run 123 succeeded but has no ci-image artifact"),
        (123, "forbidden", r"Cannot verify ci-image for CI run 123. .*HTTP 403"),
        (123, "malformed", "Malformed artifact-list response for CI run 123"),
    ],
)
def test_actual_cd_gate_checks_the_api_run_id_and_creates_cd_owned_session(monkeypatch, cd_gate_environment, returned_id, artifact_result, message):
    namespace = gate_namespace()
    run = dict(valid_run(), id=returned_id)
    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        assert timeout == 30
        if "/build/builds/123?" in request.full_url:
            return io.BytesIO(json.dumps(run).encode())
        if "/build/builds/123/artifacts?" in request.full_url:
            assert request.full_url.endswith("api-version=7.1")
            if artifact_result == "forbidden":
                raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
            artifacts = {
                "present": {"count": 1, "value": [IMAGE_ARTIFACT]},
                "missing": {"count": 0, "value": []},
                "malformed": {"value": "unexpected"},
            }[artifact_result]
            return io.BytesIO(json.dumps(artifacts).encode())
        assert "/distributedtask/environments?" in request.full_url
        return io.BytesIO(json.dumps({"value": [{"id": 7, "name": "verikyb-dev"}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(namespace["subprocess"], "check_output", lambda arguments, **kwargs: (COMMIT if arguments[-1] == "HEAD" else TREE) + "\n")
    receipt = Path(cd_gate_environment["RELEASE_DIR"]) / "release.json"
    if message is not None:
        with pytest.raises(SystemExit, match=message):
            namespace["main"]()
        assert len(calls) == (1 if returned_id != 123 else 2)
        assert not receipt.exists()
    else:
        namespace["main"]()
        assert len(calls) == 3
        assert "/build/builds/123/artifacts?" in calls[1]
        assert "/distributedtask/environments?" in calls[2]
        release = json.loads(receipt.read_text())
        assert release["ciRunId"] == 123
        assert release["ciStatus"] == "completed"
        assert release["ciResult"] == "succeeded"
        assert release["sourceCommit"] == COMMIT
        assert release["sourceTree"] == TREE
        assert release["cdRunId"] == "456"
        assert release["cdDefinitionId"] == "3"
        assert release["qaRequested"] is False
        assert release["uatSyncRequested"] is False


@pytest.mark.parametrize("override", [None, "cdRunId", "qaRequested", "uatSyncRequested", "sourceCommit", "missing-digest"])
def test_binding_ci_image_cannot_override_cd_identity_or_approval_flags(monkeypatch, tmp_path, override):
    source = next(block for block in python_blocks(document("azure-pipelines.backend.yml")) if "validate_ci_image" in block and "allowed =" in block)
    release_dir, image_dir = tmp_path / "release", tmp_path / "ci-image"
    release_dir.mkdir()
    image_dir.mkdir()
    original = {"cdRunId": "456", "cdDefinitionId": "3", "qaRequested": False, "uatSyncRequested": False, "sourceCommit": COMMIT}
    release_path = release_dir / "release.json"
    release_path.write_text(json.dumps(original))
    (image_dir / "ci-image.json").write_text("{}")
    verified = {
        "registry": "verikybacrps2026.azurecr.io",
        "imageRepository": "verikyb-backend",
        "digest": "sha256:" + "c" * 64,
        "imageReference": "verikybacrps2026.azurecr.io/verikyb-backend@sha256:" + "c" * 64,
        "buildImageId": "sha256:" + "d" * 64,
        "ciDockerfileSha256": "e" * 64,
        "ciLockfileSha256": "f" * 64,
    }
    if override == "missing-digest":
        verified.pop("digest")
    elif override is not None:
        verified[override] = "untrusted-override"
    module = types.ModuleType("image_evidence")
    module.read_json = lambda path: json.loads(Path(path).read_text())
    module.validate_ci_image = lambda *args: verified
    monkeypatch.setitem(sys.modules, "image_evidence", module)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    for key, value in {"BUILD_SOURCESDIRECTORY": str(tmp_path), "RELEASE_DIR": str(release_dir), "CI_IMAGE_DIR": str(image_dir), "PRIVATE_PROBE_IMAGE": "reviewed-test-pin"}.items():
        monkeypatch.setenv(key, value)
    if override is not None:
        with pytest.raises(SystemExit, match="Unexpected image-evidence fields"):
            exec(compile(source, "CD evidence binding", "exec"), {})
        assert json.loads(release_path.read_text()) == original
    else:
        exec(compile(source, "CD evidence binding", "exec"), {})
        release = json.loads(release_path.read_text())
        assert all(release[key] == value for key, value in original.items())
        assert all(release[key] == value for key, value in verified.items())


def test_private_runtime_and_protected_uat_qa_graph_remain_required():
    cd = document("azure-pipelines.backend.yml")
    defaults = {parameter["name"]: parameter["default"] for parameter in cd["parameters"]}
    assert defaults["syncUat"] is False
    assert defaults["promoteQa"] is False
    dev = next(stage for stage in cd["stages"] if stage.get("stage") == "Deploy_dev")
    assert dev["dependsOn"] == "Build"
    assert dev["condition"] == "succeeded()"
    assert dev["jobs"][0]["environment"] == "verikyb-dev"
    sync = next(stage for stage in cd["stages"] if "${{ if eq(parameters.syncUat, true) }}" in stage)["${{ if eq(parameters.syncUat, true) }}"][0]
    assert set(sync["dependsOn"]) == {"Build", "Deploy_dev"}
    assert sync["condition"] == "succeeded()"
    qa_key = "${{ if and(eq(parameters.syncUat, true), eq(parameters.promoteQa, true)) }}"
    qa = next(stage for stage in cd["stages"] if qa_key in stage)[qa_key][0]
    assert set(qa["dependsOn"]) == {"Build", "Deploy_dev", "Sync_uat"}
    assert qa["condition"] == "succeeded()"
    assert qa["jobs"][0]["environment"] == "verikyb-qa"
    helper = next(block for block in python_blocks(cd) if "REVISION_QUERY =" in block)
    tree = ast.parse(helper)
    assert sum(isinstance(node, ast.Import) and any(alias.name == "private_probe" for alias in node.names) for node in tree.body) == 1
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    calls = [node for node in ast.walk(main) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "private_probe"]
    assert {call.func.attr for call in calls} >= {"prepare", "verify", "write_new_receipt"}
    source = ast.get_source_segment(helper, main)
    assert source.index("private_probe.verify(") < source.index("private_probe.write_new_receipt(")
    assert '"deploymentVerified": True' in source
    assert '"runtimeVerified": True' in source
    approval = gate_namespace()["validate_qa_approval"]
    checks = {"value": [{"type": {"name": "Approval"}, "isDisabled": False, "resource": {"type": "environment", "id": 7}, "settings": {"approvers": [{"id": "offline-test-approver"}], "requesterCannotBeApprover": True}}]}
    approval(checks, 7)
    for settings in ({"approvers": [], "requesterCannotBeApprover": True}, {"approvers": [{"id": "offline-test-approver"}], "requesterCannotBeApprover": False}):
        bad = copy.deepcopy(checks)
        bad["value"][0]["settings"] = settings
        with pytest.raises(SystemExit):
            approval(bad, 7)

#!/usr/bin/env bash
# Credential-free trusted CI build. Publishing is a separate job.
set -euo pipefail
python3 -I -B -u - <<'PY'
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def command(arguments, timeout=90, capture=True, check=True, show_errors=False):
    try:
        result = subprocess.run(arguments, check=False, stdout=subprocess.PIPE if capture else None,
                                stderr=subprocess.PIPE if capture and not show_errors else None, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as _error:
        raise SystemExit("Local image operation failed or timed out; inspect the CI job before retrying.") from None
    require(not check or result.returncode == 0, "Local image operation failed; no verified build artifact is available.")
    return result.stdout.strip() if capture and result.returncode == 0 else result.returncode


def scoped_path(value, root):
    path = Path(value)
    require(path.is_absolute(), "Build/cache paths must be absolute.")
    resolved = path.resolve()
    require(resolved != root and root in resolved.parents, "Build/cache path must remain inside Pipeline.Workspace.")
    require(Path(os.path.abspath(path)) == resolved, "Symlinked build/cache paths require separate review.")
    return resolved


def cache_available(directory):
    """A miss is optional; a malformed nonempty directory is never overwritten."""
    if not directory.exists():
        return False
    require(directory.is_dir() and not directory.is_symlink(), "Unexpected cache path type.")
    if not any(directory.iterdir()):
        return False
    try:
        index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as _error:
        raise SystemExit("Malformed nonempty Docker cache; inspect or rotate it before retrying.") from None
    require(isinstance(index, dict) and index.get("schemaVersion") == 2
            and isinstance(index.get("manifests"), list) and index["manifests"], "Unexpected Docker cache index.")
    for manifest in index["manifests"]:
        require(isinstance(manifest, dict) and isinstance(manifest.get("digest"), str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", manifest["digest"])
                and type(manifest.get("size")) is int and manifest["size"] > 0,
                "Unexpected Docker cache manifest descriptor.")
        blob = directory / "blobs" / "sha256" / manifest["digest"].split(":", 1)[1]
        require(blob.is_file() and not blob.is_symlink() and blob.stat().st_size == manifest["size"],
                "Docker cache manifest is missing or has an unexpected size.")
        require(hashlib.sha256(blob.read_bytes()).hexdigest() == manifest["digest"].split(":", 1)[1],
                "Docker cache manifest digest mismatch.")
    return True


def verify_dependencies(directory, sources):
    helper = sources / "deploy" / "ci" / "prepare_wheelhouse.py"
    require(helper.is_file(), "Dependency bundle verifier is unavailable.")
    verifier = runpy.run_path(str(helper), run_name="dependency_verifier")
    # The build agent need not install uv. Docker independently regenerates the
    # locked export with pinned uv before installing anything from this bundle.
    verifier["verify"](directory, sources, requirements=directory / "requirements.txt")


def build_arguments(builder, tag, commit, definition, run, cache, exported, available, wheelhouse):
    arguments = ["docker", "buildx", "build", "--builder", builder, "--platform", "linux/amd64",
                 "--load", "--pull", "--file", "Dockerfile", "--progress", "plain",
                 "--build-context", "dependency_wheels=" + str(wheelhouse),
                 "--label", "org.opencontainers.image.revision=" + commit,
                 "--label", "org.opencontainers.image.source=https://github.com/APLonly/verikyb",
                 "--label", "verikyb.ci.runId=" + run,
                 "--label", "verikyb.ci.definitionId=" + definition,
                 "--cache-to", "type=local,dest=" + str(exported) + ",mode=max", "--tag", tag]
    if available:
        arguments += ["--cache-from", "type=local,src=" + str(cache)]
    return arguments + ["."]


def rotate_cache(cache, exported, root):
    cache, exported = scoped_path(cache, root), scoped_path(exported, root)
    require(cache_available(exported), "BuildKit did not export a complete local cache.")
    backup = cache.parent / ("verikyb-cache-backup-" + uuid.uuid4().hex)
    require(not backup.exists(), "Unexpected cache backup collision.")
    moved = False
    if cache.exists():
        cache_available(cache)
        cache.rename(backup)
        moved = True
    try:
        exported.rename(cache)
    except OSError:
        if moved and not cache.exists():
            backup.rename(cache)
        raise SystemExit("Cache rotation failed; the previous cache was retained where possible.") from None
    if moved:
        # Only the validated old cache, renamed by this function, is removed.
        shutil.rmtree(scoped_path(backup, root))


def smoke(tag, image_id):
    runner = Path(os.environ["BUILD_SOURCESDIRECTORY"]) / "deploy" / "local" / "verify_image.py"
    require(runner.is_file(), "Private image verifier is missing.")
    arguments = [sys.executable, "-I", "-B", str(runner), tag, "--expected-id", image_id, "--prepare-database"]
    try:
        receipt = json.loads(command(arguments, timeout=720, show_errors=True))
    except (ValueError, TypeError):
        raise SystemExit("Malformed smoke verification evidence.") from None
    require(isinstance(receipt, dict) and receipt.get("imageId") == image_id, "Private smoke image identity differs.")
    result = receipt.get("smoke")
    require(isinstance(result, dict) and set(result) == {"health", "docs", "openapi"}
            and all(type(code) is int and code == 200 for code in result.values()), "Incomplete private smoke evidence.")
    return result


def main():
    environment = os.environ
    require(environment.get("BUILD_REASON") in ("Manual", "IndividualCI", "BatchedCI"), "Release images require trusted branch CI.")
    require(environment.get("BUILD_SOURCEBRANCH") in ("refs/heads/dev", "refs/heads/main")
            and environment.get("BUILD_REPOSITORY_NAME") == "APLonly/verikyb", "Unexpected image source context.")
    commit = environment["BUILD_SOURCEVERSION"]
    run, attempt, definition = environment["BUILD_BUILDID"], environment["SYSTEM_JOBATTEMPT"], environment["SYSTEM_DEFINITIONID"]
    require(re.fullmatch(r"[0-9a-f]{40}", commit) and all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run, attempt, definition)), "Invalid producer identity.")
    require(environment.get("CI_DEFINITION_ID") == definition, "Build must use the trusted CI definition.")
    require(command(["git", "rev-parse", "HEAD"]) == commit, "Checkout differs from the CI source commit.")
    require(environment.get("IMAGE_REPOSITORY") == "verikyb-backend", "Unexpected image repository.")
    tag = environment["BUILD_IMAGE_TAG"]
    require(tag == "verikyb-backend:ci-" + run + "-" + attempt, "Unexpected local image tag.")
    workspace = Path(environment["PIPELINE_WORKSPACE"]).resolve()
    require(workspace.is_dir(), "Pipeline.Workspace is unavailable.")
    cache = scoped_path(environment["BUILD_CACHE_DIR"], workspace)
    evidence = scoped_path(environment["BUILD_EVIDENCE_DIR"], workspace)
    archive = scoped_path(environment["IMAGE_ARCHIVE"], workspace)
    wheelhouse = scoped_path(environment["BUILD_WHEELHOUSE_DIR"], workspace)
    require(wheelhouse.is_dir() and not wheelhouse.is_symlink(), "Verified dependency bundle is required; no Docker network fallback.")
    require(all(wheelhouse != path and wheelhouse not in path.parents and path not in wheelhouse.parents for path in (cache, evidence)),
            "Dependency bundle, cache and evidence directories must be separate.")
    verify_dependencies(wheelhouse, Path(environment["BUILD_SOURCESDIRECTORY"]).resolve())
    require(cache != evidence and cache not in evidence.parents and evidence not in cache.parents,
            "Cache and evidence directories must be separate.")
    require(archive == evidence / "image.tar", "Image archive must use this attempt's evidence directory.")
    require(not evidence.exists() or (evidence.is_dir() and not any(evidence.iterdir())), "Refusing to overwrite existing build evidence.")
    evidence.mkdir(parents=True, exist_ok=True)
    cache.parent.mkdir(parents=True, exist_ok=True)
    available = cache_available(cache)
    print("Local BuildKit cache available; Docker verifies layer keys." if available else "Local BuildKit cache miss; installing verified wheels with dependency networking disabled.", flush=True)
    exported = Path(tempfile.mkdtemp(prefix="verikyb-cache-export-", dir=cache.parent))
    temporary_root = Path(environment["AGENT_TEMPDIRECTORY"]).resolve()
    require(temporary_root.is_dir(), "Agent temporary directory is unavailable.")
    builder = "verikyb-ci-" + run + "-" + attempt + "-" + uuid.uuid4().hex[:12]
    created = False
    try:
        with tempfile.TemporaryDirectory(prefix="verikyb-image-", dir=temporary_root) as temporary:
            directory = Path(temporary)
            docker_config = directory / "docker-config"
            docker_config.mkdir()
            environment["DOCKER_CONFIG"] = str(docker_config)
            try:
                # A random builder name, explicit driver and no --use preserve global builder selection.
                command(["docker", "buildx", "create", "--name", builder, "--driver", "docker-container"])
                created = True
                command(build_arguments(builder, tag, commit, definition, run, cache, exported, available, wheelhouse), timeout=1800, capture=False)
                require(cache_available(exported), "No complete BuildKit cache was exported.")
                command(["docker", "buildx", "rm", builder])
                created = False
                query = ('{"id":{{json .Id}},"user":{{json .Config.User}},"os":{{json .Os}},"architecture":{{json .Architecture}},'
                         '"revision":{{json (index .Config.Labels "org.opencontainers.image.revision")}},'
                         '"source":{{json (index .Config.Labels "org.opencontainers.image.source")}},'
                         '"run":{{json (index .Config.Labels "verikyb.ci.runId")}},'
                         '"definition":{{json (index .Config.Labels "verikyb.ci.definitionId")}}}')
                image = json.loads(command(["docker", "image", "inspect", tag, "--format", query]))
                require(image.get("user") == "10001:10001" and image.get("os") == "linux" and image.get("architecture") == "amd64", "Unexpected runtime user or image platform.")
                require(image.get("revision") == commit and image.get("source") == "https://github.com/APLonly/verikyb"
                        and image.get("run") == run and image.get("definition") == definition, "Built image source labels differ.")
                require(re.fullmatch(r"sha256:[0-9a-f]{64}", image.get("id", "")), "Missing actual image identity.")
                print("Checking the built image with private PostgreSQL, replay data and the UI.", flush=True)
                result = smoke(tag, image["id"])
                verified_id = command(["docker", "image", "inspect", tag, "--format", "{{.Id}}"])
                require(verified_id == image["id"], "Build tag changed during verification.")
                (evidence / "smoke.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                command(["docker", "image", "save", "--output", str(archive), tag], timeout=300)
                require(archive.is_file() and archive.stat().st_size > 0, "Image archive was not created.")
                environment["BUILD_IMAGE_ID"] = image["id"]
                environment["BUILD_IMAGE_PLATFORM"] = "linux/amd64"
                environment["BUILD_RUNTIME_USER"] = "10001:10001"
                helper = Path(environment["BUILD_SOURCESDIRECTORY"]) / "deploy" / "ci" / "image_evidence.py"
                require(helper.is_file(), "Build evidence helper is unavailable.")
                command([sys.executable, "-I", "-B", str(helper), "create-build"], capture=False)
                rotate_cache(cache, exported, workspace)
                print("Built and smoke-tested one production image; archive and actual build evidence are ready.", flush=True)
            finally:
                if created:
                    command(["docker", "buildx", "rm", builder])
                    created = False
    finally:
        # This directory was created above and is never a restored/shared cache.
        if exported.exists():
            shutil.rmtree(scoped_path(exported, workspace))


if __name__ == "__main__":
    main()
PY

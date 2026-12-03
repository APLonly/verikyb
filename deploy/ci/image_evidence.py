"""Local image evidence validation. No Azure, Docker, network or Git writes."""

import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

REPOSITORY = "APLonly/verikyb"
REGISTRY = "verikybacrps2026.azurecr.io"
IMAGE_REPOSITORY = "verikyb-backend"
TRUSTED_REASONS = {"Manual", "IndividualCI", "BatchedCI"}
BRANCHES = {"refs/heads/dev", "refs/heads/main"}
SHA = r"[0-9a-f]{40}"
HASH = r"[0-9a-f]{64}"
DIGEST = "sha256:" + HASH
SOURCE_FILES = {"dockerfileSha256": "Dockerfile", "lockfileSha256": "uv.lock", "pyprojectSha256": "pyproject.toml"}
COMMON_FIELDS = {
    "schemaVersion",
    "kind",
    "sourceRepository",
    "repositoryId",
    "sourceCommit",
    "sourceTree",
    "sourceBranch",
    "ciDefinitionId",
    "ciRunId",
    "producerReason",
    "subscriptionId",
    "imageRepository",
    "imageTag",
    "buildImageId",
    "platform",
    "runtimeUser",
    "smoke",
    "dockerfileSha256",
    "lockfileSha256",
    "pyprojectSha256",
    "archiveSha256",
    "createdAtUtc",
}
PUSH_FIELDS = {"registry", "digest", "imageReference"}


class EvidenceError(RuntimeError):
    """A validation failure with a static, credential-free message."""


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate evidence JSON key.")
        value[key] = item
    return value


def read_json(path):
    try:
        path = Path(path)
        require(path.stat().st_size <= 1024 * 1024, "Evidence JSON is too large.")
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError) as _error:
        raise EvidenceError("Required evidence is missing or malformed; no rebuild fallback is permitted.") from None
    require(isinstance(value, dict), "Evidence JSON must be an object.")
    return value


def write_new(path, value):
    path = Path(path)
    payload = json.dumps(value, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise EvidenceError("Evidence already exists; refusing overwrite or reuse.") from None


def _positive(value):
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value) is not None, "Missing or invalid trusted run/definition ID.")
    return int(value)


def _git(root, revision):
    try:
        return subprocess.check_output(["git", "rev-parse", revision], cwd=root, text=True, stderr=subprocess.PIPE, timeout=15).strip()
    except (OSError, subprocess.SubprocessError) as _error:
        raise EvidenceError("Cannot verify the checked-out source identity.") from None


def source_hashes(root):
    try:
        return {key: checksum(Path(root) / name) for key, name in SOURCE_FILES.items()}
    except OSError:
        raise EvidenceError("Required source inputs are unavailable.") from None


def _trusted_context(environment, root):
    require(environment.get("BUILD_REASON") in TRUSTED_REASONS, "Image publication requires trusted branch CI; PRs and other contexts are rejected.")
    require(environment.get("BUILD_SOURCEBRANCH") in BRANCHES, "Only dev/main branch CI can produce release images.")
    require(environment.get("BUILD_REPOSITORY_NAME") == REPOSITORY, "Unexpected source repository.")
    require(environment.get("ACR_NAME") == "verikybacrps2026" and environment.get("IMAGE_REPOSITORY") == IMAGE_REPOSITORY, "Unexpected registry or image repository.")
    definition = _positive(environment.get("CI_DEFINITION_ID"))
    require(_positive(environment.get("SYSTEM_DEFINITIONID")) == definition, "This is not the trusted CI definition.")
    run = _positive(environment.get("BUILD_BUILDID"))
    commit = environment.get("BUILD_SOURCEVERSION")
    require(isinstance(commit, str) and re.fullmatch(SHA, commit) is not None, "Invalid CI source commit.")
    require(_git(root, "HEAD") == commit, "Checkout does not match the CI source commit.")
    tree = _git(root, "HEAD^{tree}")
    require(re.fullmatch(SHA, tree) is not None, "Invalid Git tree identity.")
    repository_id = environment.get("BUILD_REPOSITORY_ID")
    require(isinstance(repository_id, str) and bool(repository_id.strip()), "Missing repository identity.")
    subscription = environment.get("EXPECTED_SUBSCRIPTION", "")
    try:
        require(str(uuid.UUID(subscription)) == subscription.casefold(), "Invalid expected subscription ID.")
    except (ValueError, AttributeError) as _error:
        raise EvidenceError("Invalid expected subscription ID.") from None
    return {
        "sourceRepository": REPOSITORY,
        "repositoryId": repository_id,
        "sourceCommit": commit,
        "sourceTree": tree,
        "sourceBranch": environment["BUILD_SOURCEBRANCH"],
        "ciDefinitionId": definition,
        "ciRunId": run,
        "producerReason": environment["BUILD_REASON"],
        "subscriptionId": subscription,
        "imageRepository": IMAGE_REPOSITORY,
    }


def _smoke(value):
    require(isinstance(value, dict) and set(value) == {"health", "docs", "openapi"} and all(type(status) is int and status == 200 for status in value.values()), "All production image smoke checks must have passed.")


def _validate_common(evidence, kind):
    fields = COMMON_FIELDS | (PUSH_FIELDS if kind == "verikyb-ci-image" else set())
    require(isinstance(evidence, dict) and set(evidence) == fields, "Unexpected or incomplete image evidence schema.")
    require(type(evidence["schemaVersion"]) is int and evidence["schemaVersion"] == 1 and evidence["kind"] == kind, "Unsupported image evidence version or kind.")
    require(evidence["sourceRepository"] == REPOSITORY and evidence["sourceBranch"] in BRANCHES and evidence["producerReason"] in TRUSTED_REASONS, "Image evidence is from an untrusted source context.")
    require(type(evidence["ciRunId"]) is int and evidence["ciRunId"] > 0 and type(evidence["ciDefinitionId"]) is int and evidence["ciDefinitionId"] > 0, "Missing CI identity in image evidence.")
    for key in ("sourceCommit", "sourceTree"):
        require(isinstance(evidence[key], str) and re.fullmatch(SHA, evidence[key]) is not None, "Invalid source identity in image evidence.")
    require(isinstance(evidence["repositoryId"], str) and bool(evidence["repositoryId"].strip()), "Missing source repository identity.")
    require(evidence["imageRepository"] == IMAGE_REPOSITORY and evidence["platform"] == "linux/amd64" and evidence["runtimeUser"] == "10001:10001", "Unexpected image repository, platform or runtime user.")
    require(
        isinstance(evidence["imageTag"], str) and re.fullmatch(rf"{re.escape(IMAGE_REPOSITORY)}:ci-{evidence['ciRunId']}-[1-9][0-9]*", evidence["imageTag"]) is not None,
        "Missing unique local image reference for this CI run.",
    )
    require(isinstance(evidence["buildImageId"], str) and re.fullmatch(DIGEST, evidence["buildImageId"]) is not None, "Invalid local Docker image ID.")
    for key in (*SOURCE_FILES, "archiveSha256"):
        require(isinstance(evidence[key], str) and re.fullmatch(HASH, evidence[key]) is not None, "Invalid source/archive checksum.")
    _smoke(evidence["smoke"])
    try:
        require(isinstance(evidence["createdAtUtc"], str), "Missing evidence creation timestamp.")
        datetime.strptime(evidence["createdAtUtc"], "%Y-%m-%dT%H:%M:%SZ")
        require(str(uuid.UUID(evidence["subscriptionId"])) == evidence["subscriptionId"].casefold(), "Invalid evidence subscription ID.")
    except (ValueError, TypeError, AttributeError) as _error:
        raise EvidenceError("Malformed evidence timestamp or subscription ID.") from None


def create_build(environment=None):
    environment = os.environ if environment is None else environment
    root = Path(environment["BUILD_SOURCESDIRECTORY"])
    evidence = {"schemaVersion": 1, "kind": "verikyb-build-image", **_trusted_context(environment, root), **source_hashes(root)}
    evidence.update(
        {
            "imageTag": environment["BUILD_IMAGE_TAG"],
            "buildImageId": environment["BUILD_IMAGE_ID"],
            "platform": environment["BUILD_IMAGE_PLATFORM"],
            "runtimeUser": environment["BUILD_RUNTIME_USER"],
            "smoke": read_json(Path(environment["BUILD_EVIDENCE_DIR"]) / "smoke.json"),
            "archiveSha256": checksum(environment["IMAGE_ARCHIVE"]),
            "createdAtUtc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    _validate_common(evidence, "verikyb-build-image")
    write_new(Path(environment["BUILD_EVIDENCE_DIR"]) / "build-image.json", evidence)
    return evidence


def validate_build(environment=None):
    environment = os.environ if environment is None else environment
    root = Path(environment["BUILD_SOURCESDIRECTORY"])
    evidence = read_json(Path(environment["BUILD_EVIDENCE_DIR"]) / "build-image.json")
    _validate_common(evidence, "verikyb-build-image")
    for key, expected in {**_trusted_context(environment, root), **source_hashes(root)}.items():
        require(evidence[key] == expected, "Build evidence does not match this trusted CI run and checkout.")
    require(evidence["archiveSha256"] == checksum(environment["IMAGE_ARCHIVE"]), "Docker archive checksum differs from verified build evidence.")
    require(evidence["smoke"] == read_json(Path(environment["BUILD_EVIDENCE_DIR"]) / "smoke.json"), "Smoke evidence changed after image verification.")
    return evidence


def record_push(environment=None):
    environment = os.environ if environment is None else environment
    evidence = validate_build(environment)
    digest = environment.get("IMAGE_DIGEST", "")
    require(re.fullmatch(DIGEST, digest) is not None, "Missing real pushed image digest.")
    require(environment.get("REGISTRY") == REGISTRY, "Unexpected pushed registry.")
    evidence.update(
        {
            "kind": "verikyb-ci-image",
            "registry": REGISTRY,
            "digest": digest,
            "imageReference": f"{REGISTRY}/{IMAGE_REPOSITORY}@{digest}",
        }
    )
    _validate_common(evidence, "verikyb-ci-image")
    write_new(Path(environment["CI_IMAGE_DIR"]) / "ci-image.json", evidence)
    return evidence


def validate_ci_image(evidence, release, source_root):
    """Validate data only; caller must first verify the selected CI run with Azure DevOps."""
    _validate_common(evidence, "verikyb-ci-image")
    require(release.get("ciStatus") == "completed" and release.get("ciResult") == "succeeded", "Successful authenticated CI run evidence is required.")
    require(isinstance(release.get("ciReason"), str) and release["ciReason"].casefold() == evidence["producerReason"].casefold(), "CI producer reason differs from authenticated run metadata.")
    require(all(type(release.get(key)) is int and release[key] > 0 for key in ("ciRunId", "ciDefinitionId")), "Invalid authenticated CI identity.")
    for key in ("sourceRepository", "repositoryId", "sourceCommit", "sourceTree", "sourceBranch", "ciDefinitionId", "ciRunId", "subscriptionId"):
        require(key in release and evidence[key] == release[key], "CI image provenance does not match the selected successful source/run.")
    for key, expected in source_hashes(source_root).items():
        require(evidence[key] == expected, "CI image source inputs differ from the approved checkout.")
    require(evidence["registry"] == REGISTRY and isinstance(evidence["digest"], str) and re.fullmatch(DIGEST, evidence["digest"]) is not None and evidence["imageReference"] == f"{REGISTRY}/{IMAGE_REPOSITORY}@{evidence['digest']}", "Unexpected registry or immutable image reference.")
    return {
        "registry": REGISTRY,
        "imageRepository": IMAGE_REPOSITORY,
        "digest": evidence["digest"],
        "imageReference": evidence["imageReference"],
        "buildImageId": evidence["buildImageId"],
        "ciDockerfileSha256": evidence["dockerfileSha256"],
        "ciLockfileSha256": evidence["lockfileSha256"],
    }


def main():
    commands = {"create-build": create_build, "validate-build": validate_build, "record-push": record_push}
    require(len(sys.argv) == 2 and sys.argv[1] in commands, "Use create-build, validate-build or record-push.")
    commands[sys.argv[1]]()
    print("Image evidence validated for this source/run; no image was built or pushed by this helper.")


if __name__ == "__main__":
    try:
        main()
    except EvidenceError as error:
        raise SystemExit(str(error)) from None
    except (OSError, ValueError, KeyError, TypeError) as _error:
        raise SystemExit("Image evidence is unavailable or malformed; release publication/promotion is blocked.") from None

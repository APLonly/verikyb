"""Offline source and artifact checks with pinned Linux scanner containers."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GITLEAKS = "zricethezav/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
TRIVY = "aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
CHECKOV = "bridgecrew/checkov@sha256:acd111fb24e3d81856817aa2fbd113f39f0d40fcc895fb7670e5421731a053bc"
DENY = {"CRITICAL", "HIGH"}
EXCEPTIONS = ROOT / "deploy/security/exceptions.json"
MAX_EXCEPTION_DAYS = 30
INTERRUPTED = (subprocess.TimeoutExpired, KeyboardInterrupt)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def run(args, allowed=(0,), timeout=300):
    result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    require(result.returncode in allowed, f"{args[0]} {args[1]} failed (exit {result.returncode}).")
    return result


def container(image, args, mounts, *, network=False, allowed=(0,), env=()):
    user = f"{os.getuid()}:{os.getgid()}" if os.name == "posix" else "10001:10001"
    command = ["docker", "run", "--rm", "--platform", "linux/amd64", "--pull", "missing", "--read-only", "--user", user, "-e", "HOME=/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=1600m"]
    if not network:
        command.extend(["--network", "none"])
    for setting in env:
        command.extend(["-e", setting])
    for source, target, writable in mounts:
        require(source.exists() and "," not in str(source), "Missing or unsupported scan path.")
        command.extend(["--mount", f"type=bind,src={source.as_posix()},dst={target}" + ("" if writable else ",readonly")])
    name = "verikyb-scan-" + uuid.uuid4().hex
    try:
        return run([*command, "--name", name, image, *args], allowed=allowed, timeout=600)
    except INTERRUPTED:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=30, check=False)
        raise


def tracked_copy(destination):
    run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--"])
    names = run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached"]).stdout.split(b"\0")
    for name in filter(None, names):
        path = Path(os.fsdecode(name))
        if path.as_posix() in {".env.example", ".env.production.example"}:
            continue
        require(not path.is_absolute() and ".." not in path.parts, "Invalid tracked path.")
        sensitive_dirs = {".ssh", ".azure", ".aws", ".docker", ".gnupg"}
        require(
            not any(p.lower().startswith(".env") or p.lower() in sensitive_dirs for p in path.parts)
            and path.suffix.lower() not in {".env", ".pem", ".pfx", ".key", ".p12", ".tfstate"}
            and (path.suffix.lower() != ".tfvars" or path.as_posix() in {"infra/terraform/environments/dev.tfvars", "infra/terraform/environments/qa.tfvars"})
            and ".tfstate." not in path.name.lower()
            and path.name.lower() not in {"id_rsa", "id_ed25519", ".git-credentials", ".netrc", "_netrc"},
            "A credential- or state-file name is tracked. Review the index without opening it in CI.",
        )
        source = ROOT / path
        require(source.is_file() and source.resolve() == source and source.is_relative_to(ROOT), "Unsafe tracked file.")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    require((destination / "azure-pipelines.yml").is_file() and (destination / "src/verikyb").is_dir(), "Incomplete checkout.")


def secrets(source, work):
    work = Path(tempfile.mkdtemp(dir=work))
    result = container(GITLEAKS, ["dir", "--redact=100", "--no-banner", "--no-color", "--ignore-gitleaks-allow", "--exit-code", "10", "--report-format", "json", "--report-path", "/out/findings.json", "/source"], [(source, "/source", False), (work, "/out", True)], allowed=(0, 10))
    findings = json.loads((work / "findings.json").read_bytes())
    require(isinstance(findings, list) and (result.returncode == 10) == bool(findings), "Invalid Gitleaks report.")
    print(f"Gitleaks found {len(findings)} potential secrets.")
    for finding in findings[:20]:
        print(json.dumps({key: finding[key] for key in ("File", "StartLine", "RuleID")}, ensure_ascii=True).replace("#", "\\u0023"))
    return not findings


def infrastructure(root, work):
    work = Path(tempfile.mkdtemp(dir=work))
    result = container(
        CHECKOV,
        ["-d", "/iac", "--framework", "terraform", "--skip-download", "--external-checks-dir", "/policy", "--output", "json", "--output-file-path", "/out", "--compact"],
        [(root / "infra/terraform", "/iac", False), (root / "deploy/security/policies", "/policy", False), (work, "/out", True)],
        env=("LOG_LEVEL=ERROR",),
        allowed=(0, 1),
    )
    report = json.loads((work / "results_json.json").read_bytes())
    summary = report["summary"]
    checks = report["results"]
    require(summary["resource_count"] > 0 and summary["passed"] + summary["failed"] > 0, "Checkov evaluated zero checks.")
    require(any(c["check_id"] == "CKV2_VKY_1" and c["resource"] == "azurerm_resource_group.existing" for c in checks["passed_checks"] + checks["failed_checks"]), "Required adoption policy did not run.")
    ok = result.returncode == 0 and not any(summary[k] for k in ("failed", "skipped", "parsing_errors"))
    return {"passed": ok, "counts": summary, "failedChecks": sorted({c["check_id"] for c in checks["failed_checks"]})}


def fresh_database(metadata, now):
    updated = datetime.fromisoformat(metadata["UpdatedAt"])
    require(metadata["Version"] == 2 and timedelta(0) <= now - updated <= timedelta(hours=24), "Stale or invalid vulnerability database.")


OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"


class UnsupportedImageLayoutError(ValueError):
    """The candidate needs a separately reviewed image selection policy."""


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate field in security evidence.")
    return result


def archive_config(archive, tag, build_image_id):
    """Bind the smoke-tested local ID to the exact config and layers seen by the scanner."""
    require(isinstance(build_image_id, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", build_image_id), "Invalid build image ID.")
    with tarfile.open(archive, "r:") as image:
        entries = {}
        for entry in image:
            require(entry.name not in entries, "Duplicate Docker archive member.")
            entries[entry.name] = entry

        def member(name, max_bytes):
            item = entries.get(name)
            require(item and item.isfile() and 0 < item.size <= max_bytes, "Invalid Docker archive member.")
            with image.extractfile(item) as stream:
                return stream.read()

        def descriptor_path(descriptor):
            digest = descriptor["digest"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Invalid OCI descriptor digest.")
            path = "blobs/sha256/" + digest[7:]
            item = entries.get(path)
            require(item and item.isfile() and type(descriptor["size"]) is int and item.size == descriptor["size"] > 0, "Invalid OCI descriptor size or blob.")
            return path

        manifest = json.loads(member("manifest.json", 1024 * 1024), object_pairs_hook=unique_object)
        require(isinstance(manifest, list) and len(manifest) == 1 and manifest[0]["RepoTags"] == [tag], "Ambiguous or different image tag.")
        name = manifest[0]["Config"]
        match = re.fullmatch(r"(?:blobs/sha256/([a-f0-9]{64})|([a-f0-9]{64})\.json)", name)
        require(match is not None, "Unsupported Docker config reference.")
        expected = match[1] or match[2]
        config_bytes = member(name, 8 * 1024 * 1024)
        require(hashlib.sha256(config_bytes).hexdigest() == expected, "Image configuration hash mismatch.")
        config_id = "sha256:" + expected
        config = json.loads(config_bytes, object_pairs_hook=unique_object)
        require(config["os"] == "linux" and config["architecture"] == "amd64", "Unexpected image platform.")
        if "index.json" not in entries:
            require(build_image_id == config_id, "Legacy Docker configuration differs from the tested image.")
            return config_id

        index = json.loads(member("index.json", 1024 * 1024), object_pairs_hook=unique_object)
        descriptors = index["manifests"]
        require(index["schemaVersion"] == 2 and index.get("mediaType", OCI_INDEX) == OCI_INDEX, "Unexpected OCI index format.")
        require(isinstance(descriptors, list) and len(descriptors) == 1, "Ambiguous OCI image selection.")
        descriptor = descriptors[0]
        if descriptor["mediaType"] != OCI_MANIFEST:
            raise UnsupportedImageLayoutError("Expected one runnable OCI manifest. Nested indexes require separate validation.")
        manifest_bytes = member(descriptor_path(descriptor), 8 * 1024 * 1024)
        manifest_id = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
        require(manifest_id == descriptor["digest"], "OCI manifest hash mismatch.")
        oci = json.loads(manifest_bytes, object_pairs_hook=unique_object)
        require(oci["schemaVersion"] == 2 and oci["mediaType"] == OCI_MANIFEST, "Unexpected OCI manifest format.")
        require(oci["config"]["mediaType"] == OCI_CONFIG and descriptor_path(oci["config"]) == name, "OCI and Docker configuration differ.")
        layers = oci["layers"]
        require(isinstance(layers, list) and layers, "Missing OCI layers.")
        paths = [descriptor_path(layer) for layer in layers]
        require(paths == manifest[0]["Layers"], "OCI and Docker layers differ.")
        for layer, path in zip(layers, paths, strict=True):
            with image.extractfile(entries[path]) as stream:
                require("sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() == layer["digest"], "OCI layer hash mismatch.")
        require(build_image_id in (manifest_id, config_id), "OCI archive differs from the tested image.")
        return config_id


def approved_exceptions(path, today):
    """Return the approved, unexpired exceptions. Without a recorded approval there are none."""
    document = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    require(set(document) == {"schemaVersion", "approval", "exceptions"} and document["schemaVersion"] == 1, "Unexpected exception file format.")
    approval = document["approval"]
    if approval is not None:
        require(set(approval) == {"approvedBy", "approvedOn", "reference"} and all(isinstance(v, str) and v.strip() for v in approval.values()), "Incomplete exception approval.")
        approved = date.fromisoformat(approval["approvedOn"])
        require(approved <= today, "Exception approval is dated in the future.")
    active = {}
    for row in document["exceptions"]:
        require(set(row) == {"id", "severity", "packages", "reason", "owner", "expiresOn"}, "Unexpected exception fields.")
        require(all(isinstance(row[k], str) and row[k].strip() for k in ("id", "reason", "owner", "expiresOn")) and row["severity"] in DENY, "Incomplete exception.")
        require(isinstance(row["packages"], dict) and row["packages"], "An exception must name its packages.")
        expires = date.fromisoformat(row["expiresOn"])
        for name, version in row["packages"].items():
            require(isinstance(version, str) and version.strip(), "An exception must name exact versions.")
            key = (row["id"], name, version, row["severity"])
            require(key not in active, "Duplicate exception.")
            active[key] = expires
    if approval is None:
        return {}
    require(all(expires - approved <= timedelta(days=MAX_EXCEPTION_DAYS) for expires in active.values()), "An exception lasts longer than 30 days.")
    return {key: expires for key, expires in active.items() if today <= expires}


def scan_archive(archive, work, reports, expected_config):
    work = Path(tempfile.mkdtemp(dir=work))
    cache = work / "cache"
    cache.mkdir()
    output = work / "output"
    output.mkdir()
    options = ["image", "--cache-dir", "/cache", "--skip-version-check", "--disable-telemetry", "--no-progress"]
    # Only the DB fetch has network access. Its only mount is an empty scratch cache.
    container(TRIVY, [*options, "--download-db-only"], [(cache, "/cache", True)], network=True)
    metadata = json.loads((cache / "db/metadata.json").read_bytes())
    fresh_database(metadata, datetime.now(UTC))
    inputs = [(archive, "/input/candidate.tar", False), (cache, "/cache", True), (output, "/out", True)]
    options += ["--cache-backend", "memory", "--skip-db-update", "--skip-java-db-update", "--offline-scan", "--input", "/input/candidate.tar"]
    container(TRIVY, [*options, "--format", "cyclonedx", "--output", "/out/verikyb.cdx.json"], inputs)
    container(TRIVY, [*options, "--scanners", "vuln", "--format", "json", "--output", "/out/trivy.json"], inputs)
    return summarize(output, reports, metadata["UpdatedAt"], expected_config)


def summarize(work, reports, updated, expected_config):
    inventory = work / "verikyb.cdx.json"
    sbom = json.loads(inventory.read_bytes())
    report = json.loads((work / "trivy.json").read_bytes())
    require(sbom["bomFormat"] == "CycloneDX" and isinstance(sbom["components"], list) and sbom["components"], "Missing SBOM components.")
    image_ids = [item["value"] for item in sbom["metadata"]["component"]["properties"] if item["name"] == "aquasecurity:trivy:ImageID"]
    require(image_ids == [expected_config] == [report["Metadata"]["ImageID"]], "Archive, SBOM and scan image configuration differ.")
    require({"os-pkgs", "lang-pkgs"} <= {item["Class"] for item in report["Results"]}, "Expected OS and language package scans.")
    findings = [{k: row.get(k, "") for k in ("VulnerabilityID", "PkgName", "InstalledVersion", "FixedVersion", "Severity")} for target in report["Results"] for row in target.get("Vulnerabilities", [])]
    counts = Counter(row["Severity"] for row in findings)
    require(set(counts) <= {"UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"}, "Unknown severity format.")
    shutil.copyfile(inventory, reports / inventory.name)
    exceptions = approved_exceptions(EXCEPTIONS, datetime.now(UTC).date())
    blocking = []
    accepted = 0
    for row in findings:
        if row["Severity"] not in DENY:
            continue
        expires = exceptions.get((row["VulnerabilityID"], row["PkgName"], row["InstalledVersion"], row["Severity"]))
        # A finding with a published fix always blocks, even when an exception names it.
        if expires is None or row["FixedVersion"]:
            blocking.append(row)
        else:
            row["exceptionExpiresOn"] = expires.isoformat()
            accepted += 1
    return {"passed": not blocking, "databaseUpdatedAt": updated, "imageConfig": image_ids[0], "components": len(sbom["components"]), "counts": counts, "accepted": accepted, "blocking": len(blocking), "findings": findings}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-only", action="store_true")
    parser.add_argument("--iac-only", action="store_true")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--reports", type=Path)
    args = parser.parse_args()
    require(not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT"), "Use the local Docker engine.")
    with tempfile.TemporaryDirectory(prefix="verikyb-scan-") as folder:
        work = Path(folder).resolve()
        config = work / "client"
        config.mkdir()
        os.environ["DOCKER_CONFIG"] = str(config)
        if args.source_only or args.iac_only:
            require(args.source_only != args.iac_only and not args.archive and not args.reports, "Conflicting scan modes.")
            if args.iac_only:
                policy = infrastructure(ROOT, work)
                print("Checkov", policy["counts"]["passed"], "passed,", policy["counts"]["failed"], "failed")
                return policy["passed"]
            source = work / "source"
            tracked_copy(source)
            return secrets(source, work)
        require(args.archive and args.reports, "An archive and new report directory are required.")
        archive = args.archive.resolve(strict=True)
        reports = args.reports.resolve()
        reports.mkdir()
        evidence = json.loads((archive.parent / "build-image.json").read_bytes(), object_pairs_hook=unique_object)
        expected = evidence["archiveSha256"]
        require(digest(archive) == expected, "Candidate archive differs from build evidence.")
        expected_config = archive_config(archive, evidence["imageTag"], evidence["buildImageId"])
        policy = infrastructure(ROOT, work)
        scan = scan_archive(archive, work, reports, expected_config)
        require(digest(archive) == expected, "Archive changed during analysis.")
        result = {"archiveSha256": expected, "checkov": policy, "trivy": scan}
        (reports / "summary.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print("Checkov", policy["counts"], "Trivy", dict(scan["counts"]), "SBOM components", scan["components"], "accepted", scan["accepted"], "blocking", scan["blocking"])
        print("##vso[task.setvariable variable=securityResultsReady;isReadOnly=true]true")
        return policy["passed"] and scan["passed"]


if __name__ == "__main__":
    try:
        if not main():
            sys.exit("Security findings require review before release.")
    except UnsupportedImageLayoutError as error:
        sys.exit(str(error))
    except (OSError, tarfile.TarError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        sys.exit(f"Security scan incomplete ({type(error).__name__}). Check scanner availability, input reports and database freshness.")

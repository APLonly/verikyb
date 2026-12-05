"""Prepare and verify raw, lock-hashed wheels; never copy a host virtual environment."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

UV_VERSION = "0.12.5"
TARGET = {"python": "3.14", "implementation": "cp", "abi": "cp314", "os": "linux", "architecture": "amd64", "maxGlibc": "2.36"}
PLATFORMS = [f"manylinux_2_{minor}_x86_64" for minor in range(36, 4, -1)] + ["manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
WHEEL = re.compile(r"([A-Za-z0-9_]+)-([A-Za-z0-9_.!+]+)(?:-[0-9][A-Za-z0-9_]*)?-([A-Za-z0-9_.]+)-([A-Za-z0-9_.]+)-([A-Za-z0-9_.]+)\.whl")
FIELDS = {"schemaVersion", "kind", "target", "uvVersion", "lockfileSha256", "pyprojectSha256", "requirementsSha256", "preparerSha256", "wheels"}


class WheelhouseError(RuntimeError):
    """A bounded, credential-free diagnostic suitable for pipeline logs."""


def require(condition, message):
    if not condition:
        raise WheelhouseError(message)


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def plain_path(path):
    path = Path(path)
    require(path.is_absolute(), "Wheelhouse paths must be absolute.")
    for item in (path, *path.parents):
        require(not item.is_symlink() and not (hasattr(item, "is_junction") and item.is_junction()), "Symlinked wheelhouse paths are forbidden.")
    return path


def wheel_identity(filename):
    match = WHEEL.fullmatch(filename)
    require(match is not None, "Unexpected wheel filename.")
    name, version, python_tags, abi_tags, platform_tags = match.groups()
    compatible = False
    for python_tag in python_tags.split("."):
        for abi in abi_tags.split("."):
            if abi == "none" and python_tag in ("py3", "py314", "cp314"):
                compatible = compatible or any(tag == "any" or tag in PLATFORMS for tag in platform_tags.split("."))
            elif (abi == "cp314" and python_tag == "cp314") or (abi == "abi3" and re.fullmatch(r"cp3[0-9]+", python_tag) and 2 <= int(python_tag[3:]) <= 14):
                compatible = compatible or any(tag in PLATFORMS for tag in platform_tags.split("."))
    require(compatible, "Wheel is incompatible with CPython 3.14, Linux amd64, Debian Bookworm.")
    return canonical(name), version


def lock_wheels(root):
    try:
        lock = tomllib.loads((Path(root) / "uv.lock").read_text(encoding="utf-8"))
        packages = lock["package"]
        require(isinstance(packages, list) and packages, "Lockfile contains no package list.")
        result = {}
        for package in packages:
            if package.get("source") == {"editable": "."} and package.get("name") == "verikyb":
                continue
            require(package.get("source") == {"registry": "https://pypi.org/simple"}, "Only the approved PyPI registry and local project are permitted.")
            for wheel in package.get("wheels", []):
                parsed = urlsplit(wheel["url"])
                require(parsed.scheme == "https" and parsed.netloc == "files.pythonhosted.org" and not parsed.query and not parsed.fragment, "Unexpected locked wheel origin.")
                filename = unquote(parsed.path.rsplit("/", 1)[-1])
                require(WHEEL.fullmatch(filename) is not None and "/" not in filename and "\\" not in filename, "Unexpected locked wheel filename.")
                require(re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"]) is not None and type(wheel["size"]) is int and wheel["size"] > 0, "Locked wheel is missing a valid hash or size.")
                entry = {"filename": filename, "sha256": wheel["hash"].removeprefix("sha256:"), "size": wheel["size"]}
                require(filename not in result or result[filename] == entry, "Conflicting wheel entries in lockfile.")
                result[filename] = entry
        require(result, "Lockfile contains no verified wheels.")
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as _error:
        raise WheelhouseError("Lockfile wheel metadata is missing or malformed.") from None


def run(arguments, timeout=120):
    try:
        environment = dict(os.environ, PIP_CONFIG_FILE=os.devnull, PIP_NO_INPUT="1")
        completed = subprocess.run(arguments, text=True, capture_output=True, check=False, timeout=timeout, env=environment)
    except (OSError, subprocess.TimeoutExpired) as _error:
        raise WheelhouseError("Dependency preparation command failed or exceeded its bounded timeout.") from None
    require(completed.returncode == 0, "Dependency preparation command failed; no verified bundle was published. Inspect network access without exposing proxy credentials.")
    return completed.stdout


def export_requirements(root):
    version = run(["uv", "--version"]).split()
    require(len(version) >= 2 and version[:2] == ["uv", UV_VERSION], "Dependency preparation requires uv 0.12.5.")
    return run(["uv", "export", "--project", str(Path(root)), "--locked", "--offline", "--no-dev", "--no-emit-project", "--no-header", "--format", "requirements.txt"])


def requirement_pins(requirements):
    require(isinstance(requirements, str) and 0 < len(requirements.encode()) <= 2 * 1024 * 1024, "Missing or oversized exported requirements.")
    pins = set()
    for line in requirements.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.!+]*)(?:\s|$)", stripped)
        if match:
            pins.add((canonical(match[1]), match[2]))
        else:
            require(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}(?:\s+\\)?", stripped) is not None, "Exported requirements contain an unexpected source or directive.")
    require(pins and "--hash=sha256:" in requirements, "Exported requirements must contain exact pins and hashes.")
    return pins


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate wheelhouse manifest JSON key.")
        value[key] = item
    return value


def read_manifest(path):
    try:
        require(path.is_file() and path.stat().st_size <= 2 * 1024 * 1024, "Missing or oversized wheelhouse manifest.")
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
        require(isinstance(value, dict) and set(value) == FIELDS, "Unexpected wheelhouse manifest structure.")
        return value
    except (OSError, ValueError, TypeError) as _error:
        raise WheelhouseError("Wheelhouse manifest is missing or malformed.") from None


def metadata(root, requirements):
    return {
        "schemaVersion": 1,
        "kind": "verikyb-wheelhouse",
        "target": TARGET,
        "uvVersion": UV_VERSION,
        "lockfileSha256": checksum(Path(root) / "uv.lock"),
        "pyprojectSha256": checksum(Path(root) / "pyproject.toml"),
        "requirementsSha256": hashlib.sha256(requirements.encode()).hexdigest(),
        "preparerSha256": checksum(__file__),
    }


def inspect_wheels(directory, root, requirements):
    wheels = plain_path(directory / "wheels")
    require(wheels.is_dir() and not wheels.is_symlink(), "Verified wheel directory is missing.")
    locked = lock_wheels(root)
    pins = requirement_pins(requirements)
    result = []
    for path in sorted(wheels.iterdir()):
        require(path.is_file() and not path.is_symlink(), "Unexpected wheelhouse entry; only regular wheel files are permitted.")
        identity = wheel_identity(path.name)
        require(identity in pins, "Wheel is not named in the locked production requirements.")
        require(path.name in locked, "Wheel is absent from the approved lockfile.")
        entry = locked[path.name]
        require(path.stat().st_size == entry["size"] and checksum(path) == entry["sha256"], "Wheel size or SHA-256 differs from uv.lock; refusing unverified dependencies.")
        result.append(entry)
    require(result, "Verified wheelhouse is empty.")
    return result


def verify(directory, root, requirements=None):
    """Recheck immutable source hashes and all raw wheel bytes, never use cache hit as proof."""
    directory = plain_path(directory)
    require(directory.is_dir(), "Verified dependency bundle is missing; no online Docker fallback is permitted.")
    require({path.name for path in directory.iterdir()} == {"manifest.json", "requirements.txt", "wheels"}, "Unexpected or incomplete wheelhouse contents.")
    require(all(not path.is_symlink() for path in directory.iterdir()), "Symlinked wheelhouse entries are forbidden.")
    if requirements is None:
        requirements = export_requirements(root)
    elif isinstance(requirements, Path):
        requirements = requirements.read_text(encoding="utf-8")
    require((directory / "requirements.txt").read_text(encoding="utf-8") == requirements, "Dependency bundle requirements differ from the fresh locked export.")
    manifest = read_manifest(directory / "manifest.json")
    expected = metadata(root, requirements)
    require(all(type(manifest[key]) is type(value) and manifest[key] == value for key, value in expected.items()), "Dependency bundle target, tool version or source hashes differ.")
    require(manifest["wheels"] == inspect_wheels(directory, root, requirements), "Wheelhouse manifest differs from verified locked wheel files.")
    return manifest


def download_arguments():
    arguments = [sys.executable, "-m", "pip", "--isolated", "download", "--no-cache-dir", "--require-hashes", "--no-deps", "--only-binary=:all:", "--implementation", "cp", "--python-version", "3.14", "--abi", "cp314", "--abi", "abi3", "--abi", "none", "--keyring-provider", "disabled"]
    for target in PLATFORMS:
        arguments.extend(["--platform", target])
    return arguments


def check_completeness(directory):
    # Re-resolve the fresh exact pins locally before an immutable cache can be saved.
    # No index, remote requirement or pip configuration is available to this check.
    with tempfile.TemporaryDirectory(prefix="verikyb-wheel-coverage-", dir=directory.parent) as temporary:
        arguments = download_arguments()
        arguments.extend(["--no-index", "--find-links", str(directory / "wheels"), "--dest", temporary, "--requirement", str(directory / "requirements.txt")])
        run(arguments, timeout=180)


def prepare(directory, root):
    require(sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14) and sys.platform == "linux" and platform.machine().lower() in ("x86_64", "amd64"), "Prepare dependencies using the selected Linux amd64 CPython 3.14 interpreter.")
    directory = plain_path(directory)
    root = Path(root)
    requirements = export_requirements(root)
    lock_wheels(root)
    requirement_pins(requirements)
    if directory.exists() and any(directory.iterdir()):
        result = verify(directory, root, requirements)
        check_completeness(directory)
        print(f"Verified restored wheel bundle: {len(result['wheels'])} locked wheels; no package downloads.")
        return result
    require(not directory.exists() or directory.is_dir(), "Unexpected wheelhouse cache path type.")
    directory.parent.mkdir(parents=True, exist_ok=True)
    print("Wheel bundle cache miss: preparing hash-checked target wheels on the host; Docker will remain offline.", flush=True)
    with tempfile.TemporaryDirectory(prefix="verikyb-wheelhouse-", dir=directory.parent) as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        (staging / "wheels").mkdir()
        (staging / "requirements.txt").write_text(requirements, encoding="utf-8", newline="\n")
        arguments = download_arguments()
        arguments.extend(["--index-url", "https://pypi.org/simple", "--timeout", "120", "--retries", "5", "--dest", str(staging / "wheels"), "--requirement", str(staging / "requirements.txt")])
        run(arguments, timeout=1200)
        manifest = metadata(root, requirements)
        manifest["wheels"] = inspect_wheels(staging, root, requirements)
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
        verify(staging, root, requirements)
        check_completeness(staging)
        if directory.exists():
            # Only a confirmed empty cache directory is removed; incompatible caches survive.
            require(not any(directory.iterdir()), "Wheelhouse changed during preparation; refusing overwrite.")
            directory.rmdir()
        require(not directory.exists(), "Wheelhouse destination already exists; refusing overwrite.")
        shutil.move(str(staging), str(directory))
    print(f"Prepared verified wheel bundle: {len(manifest['wheels'])} locked wheels.")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "verify"))
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    arguments = parser.parse_args()
    try:
        if arguments.operation == "prepare":
            prepare(arguments.directory, arguments.root)
        else:
            result = verify(arguments.directory, arguments.root)
            print(f"Verified {len(result['wheels'])} raw locked wheels for the offline Docker build.")
    except (WheelhouseError, OSError, ValueError, TypeError) as _error:
        print(str(_error) if isinstance(_error, WheelhouseError) else "Dependency bundle validation failed; no fallback is permitted.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

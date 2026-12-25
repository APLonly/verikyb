"""Prepare a reviewed Dev rollback request from verified release evidence; no Azure calls."""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

IMAGE = r"verikybacrps2026\.azurecr\.io/verikyb-backend@sha256:[a-f0-9]{64}"
SHA = r"[a-f0-9]{40}"
HEX64 = r"[a-f0-9]{64}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate evidence field.")
        value[key] = item
    return value


def read(path):
    path = Path(path)
    require(path.suffix == ".json" and path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024, "Invalid evidence file.")
    data = path.read_bytes()
    value = json.loads(data, object_pairs_hook=unique)
    require(isinstance(value, dict), "Evidence must be an object.")
    return value, hashlib.sha256(data).hexdigest()


def validated_release(release, receipt, release_hash, app="verikyb-dev"):
    require(release["sourceRepository"] == "APLonly/verikyb" and release["sourceBranch"] in ("refs/heads/dev", "refs/heads/main"), "Unexpected source.")
    require(release["ciStatus"] == "completed" and release["ciResult"] == "succeeded" and type(release["ciRunId"]) is int and release["ciRunId"] > 0, "Successful CI evidence required.")
    require(re.fullmatch(SHA, release["sourceCommit"]) and re.fullmatch(SHA, release["sourceTree"]), "Invalid source identity.")
    image = release["imageReference"]
    require(re.fullmatch(IMAGE, image) and image.split("@")[1] == release["digest"], "Invalid immutable image.")
    for field in ("sourceRepository", "sourceCommit", "sourceTree", "sourceBranch", "ciDefinitionId", "ciRunId", "cdDefinitionId", "cdRunId", "digest", "imageReference"):
        require(receipt[field] == release[field], "Receipt identity differs from release.")
    require(
        receipt.get("targetApp") == app
        and receipt.get("status") == "succeeded"
        and receipt.get("deploymentVerified") is True
        and receipt.get("runtimeVerified") is True
        and receipt.get("healthVerified") is True
        and receipt.get("healthEndpoint") == "/health"
        and receipt.get("releaseSha256") == release_hash,
        "Verified deployment receipt required.",
    )
    revision = receipt["revision"]
    require(isinstance(revision, str) and re.fullmatch(re.escape(app) + r"--[a-z0-9-]+", revision), "Unexpected revision.")
    probe = receipt["runtimeProbe"]
    require(
        probe.get("method") == "aca-private-revision-http" and probe.get("status") == "succeeded" and probe.get("revision") == revision and all(probe.get(field) == release[field] for field in ("imageReference", "sourceCommit", "cdRunId")),
        "Private HTTP evidence mismatch.",
    )
    parsed = urlsplit(probe["target"])
    require(
        parsed.scheme == "https" and parsed.netloc == parsed.hostname and parsed.hostname and parsed.hostname.startswith(revision + ".") and parsed.hostname.endswith(".centralindia.azurecontainerapps.io") and parsed.path == "/health" and not parsed.query and not parsed.fragment,
        "Unexpected private probe endpoint.",
    )


def prepare(previous, current, live, approval, *, now):
    pre_release, pre_receipt, pre_release_hash, pre_receipt_hash = previous
    cur_release, cur_receipt, cur_release_hash, cur_receipt_hash = current
    validated_release(pre_release, pre_receipt, pre_release_hash)
    validated_release(cur_release, cur_receipt, cur_release_hash)
    require(pre_release["digest"] != cur_release["digest"], "Rollback target is already the active image.")
    require(
        live == {"targetApp": "verikyb-dev", "revision": cur_receipt["revision"], "imageReference": cur_release["imageReference"], "internalIngress": True, "minReplicas": 0, "maxReplicas": 1},
        "Live metadata differs from the currently reviewed Dev receipt.",
    )
    require(
        approval.get("approved") is True and isinstance(approval.get("approvedBy"), str) and bool(approval["approvedBy"].strip()) and approval.get("previousReceiptSha256") == pre_receipt_hash and approval.get("currentReceiptSha256") == cur_receipt_hash,
        "Rollback approval is absent or does not cover both receipts.",
    )
    expires = datetime.fromisoformat(approval["expiresAtUtc"].replace("Z", "+00:00"))
    require(expires.tzinfo is not None and expires > now, "Rollback approval expired.")
    require(
        re.fullmatch(HEX64, approval.get("currentSchemaFingerprint", "")) and approval.get("targetSchemaFingerprint") == approval["currentSchemaFingerprint"] and approval.get("databaseOwnerApproved") is True,
        "A reviewed compatible database schema is required. Escalate migration recovery separately.",
    )
    return {
        "status": "review-plan-only",
        "targetApp": "verikyb-dev",
        "expectedCurrentRevision": cur_receipt["revision"],
        "expectedCurrentImage": cur_release["imageReference"],
        "targetImage": pre_release["imageReference"],
        "pipelineParameters": {
            "sourceCommit": pre_release["sourceCommit"],
            "sourceBranch": pre_release["sourceBranch"],
            "ciRunId": pre_release["ciRunId"],
            "syncUat": False,
            "promoteQa": False,
        },
        "approvalExpiresAtUtc": approval["expiresAtUtc"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("previous-release", "previous-receipt", "current-release", "current-receipt", "live", "approval"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    previous, ph = read(args.previous_release)
    previous_receipt, prh = read(args.previous_receipt)
    current, ch = read(args.current_release)
    current_receipt, crh = read(args.current_receipt)
    live, _ = read(args.live)
    approval, _ = read(args.approval)
    print(json.dumps(prepare((previous, previous_receipt, ph, prh), (current, current_receipt, ch, crh), live, approval, now=datetime.now(UTC)), indent=2))


if __name__ == "__main__":
    try:
        main()
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        raise SystemExit("Invalid or incompatible evidence; rollback plan blocked.") from None

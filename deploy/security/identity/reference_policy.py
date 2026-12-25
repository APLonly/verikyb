"""Validate sanitized Azure Container Apps reference metadata locally. No SDK or network calls."""

import argparse
import json
import re
from pathlib import Path

GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
VAULT = re.compile(r"[a-z][a-z0-9-]{1,22}[a-z0-9]")
CORE = {"VERIKYB_DATABASE_URL": "database-url", "VERIKYB_API_TOKEN": "api-token"}


class PolicyError(ValueError):
    """Messages must never include observed values."""


def require(ok, message):
    if not ok:
        raise PolicyError(message)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "Duplicate JSON field.")
        obj[key] = value
    return obj


def read_metadata(path):
    require(path.suffix == ".json" and not path.is_symlink() and path.is_file(), "Supply a regular JSON metadata file.")
    with path.open("rb") as source:
        payload = source.read(65537)
    require(len(payload) <= 65536, "Metadata exceeds the review limit.")
    return json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)


def check_policy(policy):
    require(isinstance(policy, dict) and set(policy) == {"subscriptionId", "dev", "qa"}, "Invalid policy fields.")
    for target in ("dev", "qa"):
        row = policy[target]
        require(isinstance(row, dict) and set(row) == {"principalId", "vault", "profile"}, "Invalid target policy.")
        require(row["profile"] in ("backend", "combined"), "Unsupported application profile.")
        for identifier in (policy["subscriptionId"], row["principalId"]):
            require(isinstance(identifier, str) and GUID.fullmatch(identifier) and identifier.replace("-", "").strip("0"), "Invalid Azure identifier.")
        name = row["vault"]
        require(isinstance(name, str) and VAULT.fullmatch(name) and "--" not in name, "Invalid vault name.")
    for field in ("principalId", "vault"):
        require(policy["dev"][field] != policy["qa"][field], "Dev and QA must have distinct vaults and principals.")


def index_rows(rows, fields):
    require(isinstance(rows, list), "Expected a metadata array.")
    indexed = {}
    for row in rows:
        require(isinstance(row, dict) and set(row) == fields, "Unexpected reference fields.")
        name = row["name"]
        require(isinstance(name, str) and name and name not in indexed, "Missing or duplicate reference name.")
        require(row["hasInlineValue"] is False, "Inline values are forbidden.")
        indexed[name] = row
    return indexed


def validate(target, policy, metadata):
    """Validate the secret-only projection for one approved app and return no secret data."""
    require(target in ("dev", "qa"), "Unknown deployment environment.")
    check_policy(policy)
    approved = policy[target]
    expected_id = f"/subscriptions/{policy['subscriptionId']}/resourceGroups/verikyb-rg/providers/Microsoft.App/containerApps/verikyb-{target}"
    fields = {"id", "identityType", "principalId", "secrets", "containers"}
    require(isinstance(metadata, dict) and set(metadata) == fields, "Invalid application metadata.")
    require(isinstance(metadata["id"], str) and metadata["id"].casefold() == expected_id.casefold(), "Unexpected app scope.")
    require(metadata["identityType"] == "SystemAssigned" and metadata["principalId"] == approved["principalId"], "Unexpected app identity.")
    containers = metadata["containers"]
    require(isinstance(containers, list) and len(containers) == 1, "Expected one approved container.")
    container = containers[0]
    require(isinstance(container, dict) and set(container) == {"env"}, "Invalid container projection.")
    secrets = index_rows(metadata["secrets"], {"name", "identity", "keyVaultUrl", "hasInlineValue"})
    bindings = index_rows(container["env"], {"name", "secretRef", "hasInlineValue"})
    expected = CORE.copy()
    if approved["profile"] == "combined":
        expected["VERIKYB_WEB_SECRET_KEY"] = "web-secret-key"
    require(set(bindings) == set(expected) and set(secrets) == set(expected.values()), "Missing or unapproved secret or environment variable.")
    for variable, alias in expected.items():
        require(bindings[variable]["secretRef"] == alias, "Secret alias mismatch.")
        require(secrets[alias]["identity"] == "system", "Expected the app's system identity for Key Vault.")
        uri = f"https://{approved['vault']}.vault.azure.net/secrets/verikyb-{target}-{alias}"
        require(secrets[alias]["keyVaultUrl"] == uri, "Unexpected vault, secret name, or version.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("dev", "qa"))
    parser.add_argument("policy", type=Path)
    parser.add_argument("metadata", type=Path)
    args = parser.parse_args()
    try:
        validate(args.target, read_metadata(args.policy), read_metadata(args.metadata))
    except PolicyError as error:
        raise SystemExit(f"Reference policy rejected. {error}") from None
    except (OSError, ValueError, RecursionError) as _error:
        raise SystemExit("Unable to read valid reference metadata.") from None
    print(f"PASS {args.target} static reference policy. Azure access and runtime health require separate checks.")


if __name__ == "__main__":
    main()

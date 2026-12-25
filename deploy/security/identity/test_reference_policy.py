"""Offline policy tests using only synthetic metadata."""

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("reference_policy", ROOT / "reference_policy.py")
reference_policy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reference_policy)
PolicyError = reference_policy.PolicyError
read_metadata = reference_policy.read_metadata
validate = reference_policy.validate


class TestReferencePolicy:
    def setup_method(self):
        self.policy = read_metadata(ROOT / "policy.example.json")
        self.dev = read_metadata(ROOT / "dev.example.json")
        self.qa = read_metadata(ROOT / "qa.example.json")

    def test_both_profiles_and_unordered_entries(self):
        for target, data in (("dev", self.dev), ("qa", self.qa)):
            data["secrets"].reverse()
            data["containers"][0]["env"].reverse()
            validate(target, self.policy, data)

    def test_cross_environment(self):
        with pytest.raises(PolicyError):
            validate("dev", self.policy, self.qa)
        with pytest.raises(PolicyError):
            validate("qa", self.policy, self.dev)

    def test_separate_principals_and_vaults(self):
        for field in ("principalId", "vault"):
            policy = read_metadata(ROOT / "policy.example.json")
            policy["qa"][field] = policy["dev"][field]
            with pytest.raises(PolicyError):
                validate("dev", policy, self.dev)

    def test_unexpected_identity_or_scope(self):
        for field, value in (
            ("identityType", "SystemAssigned, UserAssigned"),
            ("principalId", self.qa["principalId"]),
            ("id", self.dev["id"].replace("verikyb-rg", "other-rg")),
            ("id", self.dev["id"].replace("000000000001", "000000000009")),
        ):
            with pytest.raises(PolicyError):
                validate("dev", self.policy, {**self.dev, field: value})

    def test_uri_must_match_exactly(self):
        row = self.dev["secrets"][0]
        uri = row["keyVaultUrl"]
        for bad in (
            self.qa["secrets"][0]["keyVaultUrl"],
            uri.replace("example-vky-dev", "example-vky-qa"),
            uri.replace("verikyb-dev", "verikyb-qa"),
            uri.replace("https:", "http:"),
            uri.replace(".net/", ".net.example.org/"),
            uri + "/version",
            uri + "?target=qa",
            uri + "#fragment",
            None,
        ):
            row["keyVaultUrl"] = bad
            with pytest.raises(PolicyError):
                validate("dev", self.policy, self.dev)

    def test_malformed_and_extra_fields(self):
        for field, value in (("secrets", None), ("containers", []), ("containers", self.dev["containers"] * 2), ("extra", None)):
            with pytest.raises(PolicyError):
                validate("dev", self.policy, {**self.dev, field: value})

    def test_duplicate_and_unexpected_rows(self):
        for rows in (self.dev["secrets"], self.dev["containers"][0]["env"]):
            for extra in (rows[0], {**rows[0], "name": "VERIKYB_TEST_DATABASE_URL"}):
                rows.append(extra)
                with pytest.raises(PolicyError):
                    validate("dev", self.policy, self.dev)
                rows.pop()
            last = rows.pop()
            with pytest.raises(PolicyError):
                validate("dev", self.policy, self.dev)
            rows.append(last)

    def test_reject_wrong_alias_and_identity(self):
        self.dev["containers"][0]["env"][0]["secretRef"] = "api-token"
        with pytest.raises(PolicyError):
            validate("dev", self.policy, self.dev)
        self.qa["secrets"][0]["identity"] = "alternate"
        with pytest.raises(PolicyError):
            validate("qa", self.policy, self.qa)

    def test_reject_every_inline_value(self):
        for row in (self.dev["secrets"][0], self.dev["containers"][0]["env"][1]):
            for flag in (True, 0, None):
                row["hasInlineValue"] = flag
                with pytest.raises(PolicyError):
                    validate("dev", self.policy, self.dev)
            row["hasInlineValue"] = False

    def test_cli_rejects_duplicates_malformed_and_sensitive_fields_without_echo(self):
        sentinel = "synthetic-display-canary"
        self.dev["secrets"][0]["value"] = sentinel
        with tempfile.TemporaryDirectory() as tmp:
            metadata = Path(tmp) / "input.json"
            for body in (json.dumps(self.dev), '{"id":"a","id":"b"}', "{", "", "x" * 65537):
                metadata.write_text(body, encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "reference_policy.py"), "dev", str(ROOT / "policy.example.json"), str(metadata)],
                    capture_output=True,
                    check=False,
                    timeout=10,
                    text=True,
                )
                assert result.returncode == 1
                assert sentinel not in result.stdout + result.stderr
                assert "Traceback" not in result.stderr

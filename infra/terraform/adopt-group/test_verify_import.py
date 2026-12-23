"""Synthetic plan checks requiring no Terraform state or Azure connection."""

import runpy
from pathlib import Path

import pytest

verify = runpy.run_path(str(Path(__file__).with_name("verify_import.py")))["verify"]

SUBSCRIPTION = "11111111-1111-1111-1111-111111111111"
GROUP_ID = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/verikyb-rg"


def example() -> dict:
    return {
        "terraform_version": "1.14.5",
        "format_version": "1.2",
        "applyable": True,
        "complete": True,
        "errored": False,
        "checks": [{"status": "pass"}],
        "resource_changes": [
            {
                "provider_name": "registry.terraform.io/hashicorp/azurerm",
                "mode": "managed",
                "type": "azurerm_resource_group",
                "address": "azurerm_resource_group.existing",
                "change": {
                    "actions": ["no-op"],
                    "importing": {"id": GROUP_ID},
                    "after": {
                        "id": GROUP_ID,
                        "name": "verikyb-rg",
                        "location": "centralindia",
                        "tags": {"project": "VeriKYB", "provisionedBy": "verikyb-azure-setup"},
                    },
                },
            }
        ],
    }


def test_import_only():
    verify(example(), SUBSCRIPTION)


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["delete", "create"], ["forget"]])
def test_rejects_changes(actions):
    plan = example()
    plan["resource_changes"][0]["change"]["actions"] = actions
    with pytest.raises(ValueError, match="alter infrastructure"):
        verify(plan, SUBSCRIPTION)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("complete", False),
        ("errored", True),
        ("resource_drift", [{}]),
        ("action_invocations", [{}]),
        ("deferred_changes", [{}]),
        ("checks", [{"status": "unknown"}]),
        ("resource_changes", example()["resource_changes"] * 2),
    ],
)
def test_rejects_drift_unknowns_and_extra_effects(key, value):
    with pytest.raises(ValueError, match=r"incomplete|drift|checks|exactly one"):
        verify({**example(), key: value}, SUBSCRIPTION)


def test_rejects_other_subscription():
    with pytest.raises(ValueError, match="import ID"):
        verify(example(), "22222222-2222-2222-2222-222222222222")


def test_rejects_retargeted_import():
    plan = example()
    plan["resource_changes"][0]["change"]["importing"]["id"] = GROUP_ID + "-other"
    with pytest.raises(ValueError, match="import ID"):
        verify(plan, SUBSCRIPTION)


def test_rejects_ordinary_no_op():
    plan = example()
    del plan["resource_changes"][0]["change"]["importing"]
    with pytest.raises(KeyError, match="importing"):
        verify(plan, SUBSCRIPTION)

"""Reject first-adoption plans that do anything beyond importing the existing group."""

import argparse
import json
import re
import sys

PROVIDER = "registry.terraform.io/hashicorp/azurerm"
GROUP = "verikyb-rg"
TAGS = {"provisionedBy": "verikyb-azure-setup", "project": "VeriKYB"}


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def verify(plan: dict, subscription: str) -> None:
    """Accept a complete Terraform 1.14.5 import plan for one existing resource group."""
    require(bool(re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", subscription)), "Invalid subscription.")
    group_id = f"/subscriptions/{subscription}/resourceGroups/{GROUP}".lower()
    require(plan["terraform_version"] == "1.14.5" and plan["format_version"].startswith("1."), "Unexpected plan format.")
    require(plan["applyable"] is True and plan["complete"] is True and plan["errored"] is False, "Plan is incomplete.")
    for key in ("resource_drift", "deferred_changes", "action_invocations", "deferred_action_invocations", "output_changes"):
        require(not plan.get(key), "Plan includes unrelated effects or drift.")
    require(plan["checks"] and all(check["status"] == "pass" for check in plan["checks"]), "Review unresolved checks.")
    managed = []
    for item in plan["resource_changes"]:
        require(item["provider_name"] == PROVIDER, "Unexpected provider.")
        if item["mode"] == "data":
            require(item["module_address"] == "module.inventory" and item["type"] in {"azurerm_resource_group", "azurerm_resources"}, "Unexpected data source.")
            require(item["change"]["actions"] in (["read"], ["no-op"]), "Unexpected data action.")
            continue
        require(item["mode"] == "managed", "Unexpected resource mode.")
        managed.append(item)
    require(len(managed) == 1, "Expected exactly one managed resource.")
    group = managed[0]
    require(group["address"] == "azurerm_resource_group.existing" and group["type"] == "azurerm_resource_group", "Unexpected target.")
    require(not group.get("previous_address") and not group.get("deposed"), "Unexpected move or replacement.")
    change = group["change"]
    require(change["actions"] == ["no-op"], "Plan would alter infrastructure.")
    require(change["importing"]["id"].lower() == group_id, "Unexpected import ID.")
    target = change["after"]
    require(target["id"].lower() == group_id and target["name"] == GROUP, "Resource ID or name differs.")
    require(target["location"].lower().replace(" ", "") == "centralindia" and target["tags"] == TAGS, "Unexpected region or tags.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription", required=True)
    args = parser.parse_args()
    try:
        verify(json.load(sys.stdin), args.subscription)
    except (AttributeError, KeyError, TypeError, ValueError) as _error:
        sys.exit("Rejected malformed, incomplete or non-import-only plan. Review the protected plan locally.")
    print("PASS first adoption contains one verified group import and zero infrastructure changes.")

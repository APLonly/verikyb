# Independently initialized root, never share its state key with inventory.
module "inventory" {
  source          = "../modules/inventory"
  subscription_id = var.subscription_id
  stages          = toset(["dev", "qa"])
}

locals {
  group_id = "/subscriptions/${var.subscription_id}/resourceGroups/verikyb-rg"
  tags = tomap({
    project       = "VeriKYB"
    provisionedBy = "verikyb-azure-setup"
  })
}

import {
  to = azurerm_resource_group.existing
  id = local.group_id
}

resource "azurerm_resource_group" "existing" {
  name     = "verikyb-rg"
  location = "centralindia"
  tags     = local.tags

  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        lower(module.inventory.resource_ids.group) == lower(local.group_id) &&
        length(module.inventory.resource_ids) == 6 &&
        module.inventory.group_tags == local.tags
      )
      error_message = "The shared inventory or exact group tags differ. Review the live baseline before import."
    }
  }
}

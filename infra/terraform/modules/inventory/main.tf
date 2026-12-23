terraform {
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "= 4.62.0"
    }
  }
}

variable "subscription_id" {
  type     = string
  nullable = false
}

variable "stages" {
  type     = set(string)
  nullable = false

  validation {
    condition     = length(var.stages) > 0 && length(setsubtract(var.stages, ["dev", "qa"])) == 0
    error_message = "Choose dev, qa or both."
  }
}

locals {
  group    = "verikyb-rg"
  group_id = "/subscriptions/${var.subscription_id}/resourceGroups/${local.group}"
  owner    = { provisionedBy = "verikyb-azure-setup" }

  required = merge({
    registry = {
      type = "Microsoft.ContainerRegistry/registries"
      name = "verikybacrps2026"
      tags = local.owner
    }
    environment = {
      type = "Microsoft.App/managedEnvironments"
      name = "verikyb-env"
      tags = local.owner
    }
    probe = {
      type = "Microsoft.App/jobs"
      name = "verikyb-health-probe"
      tags = { project = "VeriKYB", purpose = "private-health-probe" }
    }
    }, {
    for stage in var.stages : stage => {
      type = "Microsoft.App/containerApps"
      name = "verikyb-${stage}"
      tags = merge(local.owner, { stage = stage })
    }
  })
}

data "azurerm_resource_group" "current" {
  name = local.group

  lifecycle {
    postcondition {
      condition = (
        lower(self.id) == lower(local.group_id) &&
        lower(replace(self.location, " ", "")) == "centralindia" &&
        try(self.tags.provisionedBy, "") == local.owner.provisionedBy &&
        try(self.tags.project, "") == "VeriKYB"
      )
      error_message = "Resource group ID, Central India location or bootstrap tags differ. Stop and confirm ownership."
    }
  }
}

# Generic resource metadata only. Avoid dedicated application and registry
# data sources that can retrieve secrets or registry credentials.
data "azurerm_resources" "existing" {
  for_each            = local.required
  resource_group_name = data.azurerm_resource_group.current.name
  type                = each.value.type
  name                = each.value.name

  lifecycle {
    postcondition {
      condition = length(self.resources) == 1 && alltrue([
        for item in self.resources : (
          lower(item.id) == lower("${local.group_id}/providers/${each.value.type}/${each.value.name}") &&
          lower(item.type) == lower(each.value.type) &&
          lower(item.name) == lower(each.value.name) &&
          lower(replace(item.location, " ", "")) == "centralindia" &&
          alltrue([for k, v in each.value.tags : try(item.tags[k], null) == v])
        )
      ])
      error_message = "Expected exactly one Central India resource with the verified ID, type and bootstrap tags for ${each.key}."
    }
  }
}

output "resource_ids" {
  value = merge({ group = data.azurerm_resource_group.current.id }, {
    for k, result in data.azurerm_resources.existing : k => one(result.resources[*].id)
  })
}

output "group_tags" {
  value = data.azurerm_resource_group.current.tags
}

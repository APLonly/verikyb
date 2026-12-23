mock_provider "azurerm" {
  override_during = plan

  mock_data "azurerm_resource_group" {
    defaults = {
      id       = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg"
      location = "centralindia"
      tags     = { project = "VeriKYB", provisionedBy = "verikyb-azure-setup" }
    }
  }
}

variables {
  subscription_id = "11111111-1111-1111-1111-111111111111"
  stage           = "dev"
}

override_data {
  target = module.inventory.data.azurerm_resources.existing["registry"]
  values = {
    resources = [{
      name                = "verikybacrps2026"
      type                = "Microsoft.ContainerRegistry/registries"
      id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.ContainerRegistry/registries/verikybacrps2026"
      location            = "Central India"
      resource_group_name = "verikyb-rg"
      tags                = { provisionedBy = "verikyb-azure-setup" }
    }]
  }
}

override_data {
  target = module.inventory.data.azurerm_resources.existing["environment"]
  values = {
    resources = [{
      name                = "verikyb-env"
      type                = "Microsoft.App/managedEnvironments"
      id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/managedEnvironments/verikyb-env"
      location            = "Central India"
      resource_group_name = "verikyb-rg"
      tags                = { provisionedBy = "verikyb-azure-setup" }
    }]
  }
}

override_data {
  target = module.inventory.data.azurerm_resources.existing["probe"]
  values = {
    resources = [{
      name                = "verikyb-health-probe"
      type                = "Microsoft.App/jobs"
      id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/jobs/verikyb-health-probe"
      location            = "Central India"
      resource_group_name = "verikyb-rg"
      tags                = { project = "VeriKYB", purpose = "private-health-probe" }
    }]
  }
}

override_data {
  target = module.inventory.data.azurerm_resources.existing["dev"]
  values = {
    resources = [{
      name                = "verikyb-dev"
      type                = "Microsoft.App/containerApps"
      id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/containerApps/verikyb-dev"
      location            = "Central India"
      resource_group_name = "verikyb-rg"
      tags                = { provisionedBy = "verikyb-azure-setup", stage = "dev" }
    }]
  }
}

override_data {
  target = module.inventory.data.azurerm_resources.existing["qa"]
  values = {
    resources = [{
      name                = "verikyb-qa"
      type                = "Microsoft.App/containerApps"
      id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/containerApps/verikyb-qa"
      location            = "Central India"
      resource_group_name = "verikyb-rg"
      tags                = { provisionedBy = "verikyb-azure-setup", stage = "qa" }
    }]
  }
}

run "dev_scope" {
  command = plan
  assert {
    condition = (length(output.resource_ids) == 5 &&
      endswith(output.resource_ids.dev, "/containerApps/verikyb-dev") &&
    !contains(keys(output.resource_ids), "qa"))
    error_message = "Dev inventory escaped its scope."
  }
}

run "qa_scope" {
  command = plan
  variables {
    stage = "qa"
  }
  assert {
    condition = (length(output.resource_ids) == 5 &&
      endswith(output.resource_ids.qa, "/containerApps/verikyb-qa") &&
    !contains(keys(output.resource_ids), "dev"))
    error_message = "QA inventory escaped its scope."
  }
}

run "unapproved_stage" {
  command = plan
  variables {
    stage = "production"
  }
  expect_failures = [var.stage]
}

run "invalid_subscription" {
  command = plan
  variables {
    subscription_id = "not-an-id"
  }
  expect_failures = [var.subscription_id]
}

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
  stages          = ["dev"]
}

override_data {
  target = data.azurerm_resources.existing["registry"]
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
  target = data.azurerm_resources.existing["environment"]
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
  target = data.azurerm_resources.existing["probe"]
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
  target = data.azurerm_resources.existing["dev"]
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

run "reject_group_drift" {
  command = plan
  module { source = "./modules/inventory" }

  override_data {
    target = data.azurerm_resource_group.current
    values = {
      id       = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg"
      location = "centralindia"
      tags     = { project = "VeriKYB", provisionedBy = "another-tool" }
    }
  }
  expect_failures = [data.azurerm_resource_group.current]
}

run "reject_missing_registry" {
  command = plan
  module { source = "./modules/inventory" }

  override_data {
    target = data.azurerm_resources.existing["registry"]
    values = { resources = [] }
  }
  expect_failures = [data.azurerm_resources.existing]
}

run "reject_wrong_app_stage" {
  command = plan
  module { source = "./modules/inventory" }

  override_data {
    target = data.azurerm_resources.existing["dev"]
    values = {
      resources = [{
        name                = "verikyb-dev"
        type                = "Microsoft.App/containerApps"
        id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/containerApps/verikyb-dev"
        location            = "Central India"
        resource_group_name = "verikyb-rg"
        tags                = { provisionedBy = "verikyb-azure-setup", stage = "qa" }
      }]
    }
  }
  expect_failures = [data.azurerm_resources.existing]
}

run "reject_other_region" {
  command = plan
  module { source = "./modules/inventory" }

  override_data {
    target = data.azurerm_resources.existing["environment"]
    values = {
      resources = [{
        name                = "verikyb-env"
        type                = "Microsoft.App/managedEnvironments"
        id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/verikyb-rg/providers/Microsoft.App/managedEnvironments/verikyb-env"
        location            = "East US"
        resource_group_name = "verikyb-rg"
        tags                = { provisionedBy = "verikyb-azure-setup" }
      }]
    }
  }
  expect_failures = [data.azurerm_resources.existing]
}

run "reject_substituted_probe" {
  command = plan
  module { source = "./modules/inventory" }

  override_data {
    target = data.azurerm_resources.existing["probe"]
    values = {
      resources = [{
        name                = "verikyb-health-probe"
        type                = "Microsoft.App/jobs"
        id                  = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/other-rg/providers/Microsoft.App/jobs/verikyb-health-probe"
        location            = "Central India"
        resource_group_name = "verikyb-rg"
        tags                = { project = "VeriKYB", purpose = "private-health-probe" }
      }]
    }
  }
  expect_failures = [data.azurerm_resources.existing]
}

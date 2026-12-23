variable "stage" {
  description = "Inspect the selected app alongside the shared resources."
  type        = string
  nullable    = false

  validation {
    condition     = contains(["dev", "qa"], var.stage)
    error_message = "Use dev or qa."
  }
}

module "inventory" {
  source          = "./modules/inventory"
  subscription_id = var.subscription_id
  stages          = toset([var.stage])
}

output "resource_ids" {
  description = "Verified ARM resource IDs for this stage. Container settings and secrets are outside this inventory."
  value       = module.inventory.resource_ids
}

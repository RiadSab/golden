# Shared, once-per-team resources: the Storage Account holding every Terraform
# state, and the Key Vault holding application secrets.
#
# First run uses a local state (see README.md in this folder), then the state is
# migrated into the Storage Account it creates.

terraform {
  required_version = ">= 1.6"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.20"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # Enabled after the first apply, migrated with:
  #   terraform init -migrate-state -backend-config=backend.hcl
  backend "azurerm" {}
}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = true
      recover_soft_deleted_key_vaults = true
    }
  }

  # Our service principal cannot register resource providers.
  resource_provider_registrations = "none"
}

data "azurerm_client_config" "current" {}

# The resource group is given to us: read it, never create it.
data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

locals {
  location = data.azurerm_resource_group.rg.location
  tags = {
    team         = var.team
    "managed-by" = "terraform"
    purpose      = "shared"
  }
}

resource "azurerm_storage_account" "tfstate" {
  name                = "st${var.team}tf${random_string.suffix.result}"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = local.location

  account_tier             = "Standard"
  account_replication_type = "LRS"
  account_kind             = "StorageV2"

  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  # The azurerm backend authenticates with the account key fetched by our
  # service principal (we cannot grant ourselves data-plane RBAC roles).
  shared_access_key_enabled = true

  blob_properties {
    # Lets us recover an earlier state version after a bad apply.
    versioning_enabled = true

    delete_retention_policy {
      days = 7
    }
  }

  tags = local.tags
}

resource "azurerm_storage_container" "tfstate" {
  name                  = "tfstate"
  storage_account_id    = azurerm_storage_account.tfstate.id
  container_access_type = "private"
}

resource "azurerm_key_vault" "kv" {
  name                = "kv-${var.team}-${random_string.suffix.result}"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = local.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  sku_name            = "standard"

  soft_delete_retention_days = 7
  purge_protection_enabled   = false

  # Access-policy mode (RBAC would need role assignments we cannot create).
  access_policy {
    tenant_id = data.azurerm_client_config.current.tenant_id
    object_id = data.azurerm_client_config.current.object_id

    secret_permissions = ["Get", "List", "Set", "Delete", "Purge", "Recover"]
  }

  tags = local.tags
}

# Optional: let a team member read secrets from the vault (break-glass access).
resource "azurerm_key_vault_access_policy" "readers" {
  for_each = toset(var.secret_reader_object_ids)

  key_vault_id = azurerm_key_vault.kv.id
  tenant_id    = data.azurerm_client_config.current.tenant_id
  object_id    = each.value

  secret_permissions = ["Get", "List"]
}

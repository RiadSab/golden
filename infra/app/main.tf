# Root configuration for ONE application. Each app has its own state:
#   terraform init -backend-config=... -backend-config="key=apps/<app_slug>.tfstate"
# so deploying or destroying one app never touches another.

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
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }

  # Partial configuration: the values come from `terraform init -backend-config`.
  backend "azurerm" {}
}

provider "azurerm" {
  features {
    key_vault {
      # Deleting an app purges its secrets, so the same app can be redeployed.
      purge_soft_deleted_secrets_on_destroy = true
      recover_soft_deleted_secrets          = true
    }
  }

  resource_provider_registrations = "none"
}

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

data "azurerm_key_vault" "kv" {
  name                = var.key_vault_name
  resource_group_name = var.resource_group_name
}

locals {
  # The region requested in the ticket must be the region of our resource group.
  location = coalesce(var.location, data.azurerm_resource_group.rg.location)

  tags = {
    team   = var.team
    ticket = var.ticket_id
  }
}

# One SSH key per app: a leaked key only opens one VM.
resource "tls_private_key" "ssh" {
  algorithm = "RSA"
  rsa_bits  = 4096
}

resource "random_password" "db" {
  length  = 32
  special = false # used inside a connection URL
}

module "app" {
  source = "../modules/inventaire-app"

  app_slug            = var.app_slug
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = local.location
  tags                = local.tags
  api_port            = var.api_port
  ssh_source_cidrs    = var.ssh_source_cidrs
  dns_label           = "${var.team}-${var.app_slug}"
  vm_size             = var.vm_size
  ssh_public_key      = tls_private_key.ssh.public_key_openssh

  # Fail before creating anything if the ticket asked for another region.
  depends_on = [terraform_data.region_guard]
}

resource "terraform_data" "region_guard" {
  input = local.location

  lifecycle {
    precondition {
      condition     = lower(replace(local.location, " ", "")) == lower(replace(data.azurerm_resource_group.rg.location, " ", ""))
      error_message = "Requested region '${local.location}' differs from the resource group region '${data.azurerm_resource_group.rg.location}'."
    }
  }
}

# Secrets kept in the team Key Vault (names only appear in outputs and logs).
resource "azurerm_key_vault_secret" "db_password" {
  name         = "${var.app_slug}-db-password"
  value        = random_password.db.result
  key_vault_id = data.azurerm_key_vault.kv.id
  content_type = "password"
  tags         = merge(local.tags, { app = var.app_slug })
}

resource "azurerm_key_vault_secret" "ssh_private_key" {
  name         = "${var.app_slug}-ssh-private-key"
  value        = tls_private_key.ssh.private_key_openssh
  key_vault_id = data.azurerm_key_vault.kv.id
  content_type = "ssh-private-key"
  tags         = merge(local.tags, { app = var.app_slug })
}

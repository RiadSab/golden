variable "app_slug" {
  description = "Normalized application name (validated by the agent and by the module)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,28}[a-z0-9]$", var.app_slug))
    error_message = "app_slug: 3-30 chars, lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "app_name" {
  description = "Application name as written in the ticket (display only)."
  type        = string
  default     = ""
}

variable "ticket_id" {
  description = "Azure Boards work item that requested this app."
  type        = string
  default     = "manual"
}

variable "location" {
  description = "Requested region. Empty = region of the resource group. Must equal it otherwise."
  type        = string
  default     = null
}

variable "team" {
  type    = string
  default = "golden"
}

variable "resource_group_name" {
  type    = string
  default = "rg-equipe-golden"
}

variable "key_vault_name" {
  description = "Team Key Vault created by infra/bootstrap."
  type        = string
}

variable "api_port" {
  type    = number
  default = 8000
}

variable "ssh_source_cidrs" {
  description = "Public address(es) of the deployment machine, CIDR notation."
  type        = list(string)
}

variable "vm_size" {
  type    = string
  default = "Standard_D2als_v6"
}

variable "resource_group_name" {
  description = "Resource group given to the team (read only, never created)."
  type        = string
  default     = "rg-equipe-golden"
}

variable "team" {
  description = "Short team name, used in resource names and tags."
  type        = string
  default     = "golden"

  validation {
    condition     = can(regex("^[a-z0-9]{3,8}$", var.team))
    error_message = "team must be 3-8 lowercase letters or digits (it is part of a storage account name)."
  }
}

variable "secret_reader_object_ids" {
  description = "Entra ID object IDs allowed to read Key Vault secrets (optional)."
  type        = list(string)
  default     = []
}

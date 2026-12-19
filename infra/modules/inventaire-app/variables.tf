variable "app_slug" {
  description = "Normalized application name, used in every resource name."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,28}[a-z0-9]$", var.app_slug))
    error_message = "app_slug: 3-30 chars, lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "resource_group_name" {
  type = string
}

variable "location" {
  type = string
}

variable "tags" {
  description = "Extra tags (ticket, team...) added to every resource."
  type        = map(string)
  default     = {}
}

variable "address_space" {
  type    = string
  default = "10.10.0.0/16"
}

variable "api_port" {
  description = "Public port of the API (Nginx on the VM proxies it to uvicorn)."
  type        = number
  default     = 8000
}

variable "ssh_source_cidrs" {
  description = "Addresses allowed to reach port 22 (the deployment machine)."
  type        = list(string)
}

variable "dns_label" {
  description = "Optional DNS label: <label>.<region>.cloudapp.azure.com."
  type        = string
  default     = null
}

variable "vm_size" {
  type    = string
  default = "Standard_D2als_v6"
}

variable "disk_controller_type" {
  description = "NVMe for v6 sizes; SCSI for older sizes."
  type        = string
  default     = "NVMe"
}

variable "os_disk_type" {
  type    = string
  default = "StandardSSD_LRS"
}

variable "os_disk_size_gb" {
  type    = number
  default = 30
}

variable "admin_username" {
  type    = string
  default = "azureuser"
}

variable "ssh_public_key" {
  type = string
}

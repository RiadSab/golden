output "public_ip" {
  value = azurerm_public_ip.this.ip_address
}

output "fqdn" {
  value = azurerm_public_ip.this.fqdn
}

output "admin_username" {
  value = var.admin_username
}

output "vm_id" {
  value = azurerm_linux_virtual_machine.this.id
}

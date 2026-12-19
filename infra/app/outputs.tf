output "public_ip" {
  value = module.app.public_ip
}

output "fqdn" {
  value = module.app.fqdn
}

output "admin_username" {
  value = module.app.admin_username
}

output "api_port" {
  value = var.api_port
}

output "front_url" {
  value = "http://${module.app.public_ip}"
}

output "api_url" {
  value = "http://${module.app.public_ip}:${var.api_port}"
}

output "db_password_secret_name" {
  value = azurerm_key_vault_secret.db_password.name
}

# Read by the pipeline only (written to a temporary file, never printed).
output "db_password" {
  value     = random_password.db.result
  sensitive = true
}

output "ssh_private_key" {
  value     = tls_private_key.ssh.private_key_openssh
  sensitive = true
}

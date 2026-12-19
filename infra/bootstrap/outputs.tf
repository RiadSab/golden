output "location" {
  description = "Region of the resource group: every app must be deployed here."
  value       = local.location
}

output "tf_state_storage_account" {
  description = "Put this in the pipeline variable group as TF_STATE_SA."
  value       = azurerm_storage_account.tfstate.name
}

output "tf_state_container" {
  value = azurerm_storage_container.tfstate.name
}

output "key_vault_name" {
  description = "Put this in the pipeline variable group as KEY_VAULT_NAME."
  value       = azurerm_key_vault.kv.name
}

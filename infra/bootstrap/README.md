# Bootstrap (run once per team, by hand)

Creates the Storage Account for Terraform states and the Key Vault.
Everything else is created by the pipelines.

```bash
# Credentials of the team App Registration ("Mon équipe"), never written to a file in the repo
export ARM_CLIENT_ID=... ARM_CLIENT_SECRET=... ARM_TENANT_ID=... ARM_SUBSCRIPTION_ID=...

cd infra/bootstrap
terraform init
terraform apply                # local state first

# Move the state into the new Storage Account
cp backend.hcl.example backend.hcl   # fill storage_account_name
# uncomment `backend "azurerm" {}` in main.tf
terraform init -migrate-state -backend-config=backend.hcl
rm terraform.tfstate terraform.tfstate.backup   # once the migration succeeded
terraform plan                 # must show no changes
```

Outputs to copy into the pipeline variable group:
`location`, `tf_state_storage_account`, `key_vault_name`.

Key Vault names stay reserved for 7 days after deletion (soft delete).
Do not destroy and re-create this vault during the hackathon.

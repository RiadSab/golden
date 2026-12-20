# Unit tests of deploy.rego: conftest verify --policy policy/terraform
package main

import rego.v1

vm(after) := {
	"address": "module.app.azurerm_linux_virtual_machine.this",
	"mode": "managed",
	"type": "azurerm_linux_virtual_machine",
	"change": {"actions": ["create"], "after": object.union(
		{
			"location": "swedencentral",
			"resource_group_name": "rg-equipe-golden",
			"size": "Standard_D2als_v6",
			"zone": null,
			"disable_password_authentication": true,
			"tags": {"team": "golden", "app": "inventaire"},
		},
		after,
	)},
}

nsg(rules) := {
	"address": "module.app.azurerm_network_security_group.this",
	"mode": "managed",
	"type": "azurerm_network_security_group",
	"change": {"actions": ["create"], "after": {
		"location": "swedencentral",
		"resource_group_name": "rg-equipe-golden",
		"security_rule": rules,
		"tags": {"team": "golden", "app": "inventaire"},
	}},
}

rule(port, source) := {
	"name": sprintf("r-%s", [port]),
	"direction": "Inbound",
	"access": "Allow",
	"destination_port_range": port,
	"destination_port_ranges": [],
	"source_address_prefix": source,
	"source_address_prefixes": [],
}

plan(changes) := {"resource_changes": changes}

denied(p) := {m | some m in deny with input as p}

test_compliant_vm_and_nsg_pass if {
	count(denied(plan([vm({}), nsg([rule("80", "Internet"), rule("8000", "Internet"), rule("22", "203.0.113.7/32")])]))) == 0
}

test_vm_size_is_fixed if {
	some m in denied(plan([vm({"size": "Standard_D4as_v6"})]))
	contains(m, "taille « Standard_D4as_v6 »")
}

test_region_and_resource_group if {
	msgs := denied(plan([vm({"location": "West Europe", "resource_group_name": "rg-autre"})]))
	some region_msg in msgs
	contains(region_msg, "région « West Europe »")
	some rg_msg in msgs
	contains(rg_msg, "groupe de ressources « rg-autre »")
}

test_region_spelling_is_tolerated if {
	count(denied(plan([vm({"location": "Sweden Central"})]))) == 0
}

test_no_availability_zone if {
	some m in denied(plan([vm({"zone": "2"})]))
	contains(m, "zone de disponibilité")
}

test_public_ip_without_zones if {
	pip := {"address": "pip", "mode": "managed", "type": "azurerm_public_ip", "change": {
		"actions": ["create"],
		"after": {"location": "swedencentral", "resource_group_name": "rg-equipe-golden", "zones": ["1"], "tags": {"team": "golden", "app": "x"}},
	}}
	some m in denied(plan([pip]))
	contains(m, "zones de disponibilité interdites")
}

test_ssh_never_open_to_internet if {
	some m in denied(plan([nsg([rule("22", "*")])]))
	contains(m, "ouvre le port 22 à internet")
}

test_internet_in_a_prefix_list_counts if {
	r := object.union(rule("22", ""), {"source_address_prefixes": ["203.0.113.7/32", "0.0.0.0/0"]})
	some m in denied(plan([nsg([r])]))
	contains(m, "port 22")
}

test_all_ports_open_is_denied if {
	some m in denied(plan([nsg([rule("*", "Internet")])]))
	contains(m, "port *")
}

test_port_range_is_denied if {
	some m in denied(plan([nsg([rule("8000-8100", "Internet")])]))
	contains(m, "port 8000-8100")
}

test_deny_rules_may_cover_everything if {
	r := object.union(rule("*", "*"), {"access": "Deny"})
	count(denied(plan([nsg([r])]))) == 0
}

test_postgresql_stays_local if {
	some m in denied(plan([nsg([rule("5432", "10.10.0.0/16")])]))
	contains(m, "PostgreSQL (5432)")
}

test_password_login_is_denied if {
	some m in denied(plan([vm({"disable_password_authentication": false})]))
	contains(m, "mot de passe")
}

test_owner_tags_are_required if {
	untagged := json.patch(vm({}), [{"op": "replace", "path": "/change/after/tags", "value": {"team": "golden"}}])
	some m in denied(plan([untagged]))
	contains(m, "étiquette « app » manquante")
}

test_unapproved_resource_type if {
	sa := {"address": "azurerm_storage_account.x", "mode": "managed", "type": "azurerm_storage_account", "change": {"actions": ["create"], "after": {}}}
	some m in denied(plan([sa]))
	contains(m, "n'est pas autorisé")
}

test_one_vm_per_application if {
	second := json.patch(vm({}), [{"op": "replace", "path": "/address", "value": "azurerm_linux_virtual_machine.extra"}])
	some m in denied(plan([vm({}), second]))
	contains(m, "2 VM dans un même plan")
}

test_vm_replacement_is_denied if {
	replaced := json.patch(vm({}), [{"op": "replace", "path": "/change/actions", "value": ["delete", "create"]}])
	some m in denied(plan([replaced]))
	contains(m, "supprimerait ou remplacerait")
}

test_unchanged_and_data_sources_are_ignored if {
	unchanged := json.patch(vm({"size": "Standard_D8as_v6"}), [{"op": "replace", "path": "/change/actions", "value": ["no-op"]}])
	data_source := {"address": "data.azurerm_resource_group.rg", "mode": "data", "type": "azurerm_resource_group", "change": {"actions": ["read"], "after": {}}}
	count(denied(plan([unchanged, data_source]))) == 0
}

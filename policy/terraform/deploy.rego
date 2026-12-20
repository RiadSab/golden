# The hackathon rules, checked on the Terraform plan of one application BEFORE
# anything is created in Azure:
#
#   terraform plan -out tfplan
#   terraform show -json tfplan > plan.json
#   conftest test --policy policy/terraform plan.json
#
# Input: the JSON plan (resource_changes = what apply would do, with the
# planned attribute values in change.after). Any "deny" stops the pipeline.
# Messages are in French: they end up in the pipeline logs read by the team.
package main

import rego.v1

resource_group := "rg-equipe-golden"

region := "swedencentral"

vm_size := "Standard_D2als_v6"

# One application = these resources and nothing else (any other resource needs
# the organizers' approval). Key Vault secrets go into the team's existing vault.
allowed_types := {
	"azurerm_virtual_network",
	"azurerm_subnet",
	"azurerm_network_security_group",
	"azurerm_subnet_network_security_group_association",
	"azurerm_public_ip",
	"azurerm_network_interface",
	"azurerm_linux_virtual_machine",
	"azurerm_key_vault_secret",
	"tls_private_key",
	"random_password",
	"terraform_data",
}

# Ports the application may open to the internet: front (80) and API (8000).
public_ports := {80, 8000}

internet_sources := {"*", "internet", "any", "0.0.0.0/0", "::/0"}

required_tags := {"team", "app"}

# Losing one of these loses the app's data or its public address.
never_replaced := {"azurerm_linux_virtual_machine", "azurerm_public_ip"}

changes contains rc if {
	some rc in input.resource_changes
	rc.mode == "managed"
	not rc.change.actions == ["no-op"]
	not rc.change.actions == ["read"]
}

creates_or_updates(rc) if "create" in rc.change.actions

creates_or_updates(rc) if "update" in rc.change.actions

# --- what may be created -----------------------------------------------------

deny contains msg if {
	some rc in changes
	not rc.type in allowed_types
	msg := sprintf("%s : le type « %s » n'est pas autorisé (accord des organisateurs nécessaire)", [rc.address, rc.type])
}

deny contains msg if {
	vms := [rc | some rc in changes; rc.type == "azurerm_linux_virtual_machine"; creates_or_updates(rc)]
	count(vms) > 1
	msg := sprintf("%d VM dans un même plan : une application = une seule VM", [count(vms)])
}

deny contains msg if {
	some rc in changes
	rc.type in never_replaced
	"delete" in rc.change.actions
	msg := sprintf("%s : le plan supprimerait ou remplacerait cette ressource (perte des données ou de l'adresse)", [rc.address])
}

# --- where -------------------------------------------------------------------

deny contains msg if {
	some rc in changes
	creates_or_updates(rc)
	rg := rc.change.after.resource_group_name
	is_string(rg)
	rg != resource_group
	msg := sprintf("%s : groupe de ressources « %s », seul « %s » est autorisé", [rc.address, rg, resource_group])
}

deny contains msg if {
	some rc in changes
	creates_or_updates(rc)
	location := rc.change.after.location
	is_string(location)
	lower(replace(location, " ", "")) != region
	msg := sprintf("%s : région « %s », seule « %s » est autorisée", [rc.address, location, region])
}

deny contains msg if {
	some rc in changes
	rc.type == "azurerm_linux_virtual_machine"
	creates_or_updates(rc)
	zone := rc.change.after.zone
	is_string(zone)
	zone != ""
	msg := sprintf("%s : zone de disponibilité « %s » interdite", [rc.address, zone])
}

deny contains msg if {
	some rc in changes
	rc.type == "azurerm_public_ip"
	creates_or_updates(rc)
	count(as_list(object.get(rc.change.after, "zones", null))) > 0
	msg := sprintf("%s : zones de disponibilité interdites sur l'adresse publique", [rc.address])
}

# --- how big -----------------------------------------------------------------

deny contains msg if {
	some rc in changes
	rc.type == "azurerm_linux_virtual_machine"
	creates_or_updates(rc)
	rc.change.after.size != vm_size
	msg := sprintf("%s : taille « %s », seule « %s » est autorisée (quota de 4 vCPU)", [rc.address, rc.change.after.size, vm_size])
}

# --- how exposed -------------------------------------------------------------

inbound_open_rules contains [rc.address, rule] if {
	some rc in changes
	rc.type == "azurerm_network_security_group"
	creates_or_updates(rc)
	some rule in rc.change.after.security_rule
	lower(rule.direction) == "inbound"
	lower(rule.access) == "allow"
	from_internet(rule)
}

from_internet(rule) if lower(object.get(rule, "source_address_prefix", "")) in internet_sources

from_internet(rule) if {
	some prefix in as_list(object.get(rule, "source_address_prefixes", null))
	lower(prefix) in internet_sources
}

rule_ports(rule) := {p |
	some p in array.concat([object.get(rule, "destination_port_range", "")], as_list(object.get(rule, "destination_port_ranges", null)))
	is_string(p)
	p != ""
}

# Terraform writes sets as JSON arrays, and an unset one as null.
as_list(x) := x if is_array(x)

as_list(x) := [] if not is_array(x)

deny contains msg if {
	some [address, rule] in inbound_open_rules
	some range in rule_ports(rule)
	not range_is_public(range)
	msg := sprintf("%s : la règle « %s » ouvre le port %s à internet (seuls 80 et 8000 sont publics ; SSH uniquement depuis la machine de déploiement)", [address, rule.name, range])
}

range_is_public(range) if {
	not contains(range, "-")
	range != "*"
	to_number(range) in public_ports
}

deny contains msg if {
	some rc in changes
	rc.type == "azurerm_network_security_group"
	creates_or_updates(rc)
	some rule in rc.change.after.security_rule
	lower(rule.direction) == "inbound"
	lower(rule.access) == "allow"
	some range in rule_ports(rule)
	port_in(5432, range)
	msg := sprintf("%s : la règle « %s » ouvre PostgreSQL (5432), qui doit rester local à la VM", [rc.address, rule.name])
}

port_in(port, range) if range == "*"

port_in(port, range) if to_number(range) == port

port_in(port, range) if {
	bounds := split(range, "-")
	count(bounds) == 2
	to_number(bounds[0]) <= port
	port <= to_number(bounds[1])
}

deny contains msg if {
	some rc in changes
	rc.type == "azurerm_linux_virtual_machine"
	creates_or_updates(rc)
	rc.change.after.disable_password_authentication != true
	msg := sprintf("%s : connexion par mot de passe autorisée, seule la clé SSH est acceptée", [rc.address])
}

# --- who owns it ---------------------------------------------------------------

deny contains msg if {
	some rc in changes
	creates_or_updates(rc)
	tags := rc.change.after.tags
	is_object(tags)
	some tag in required_tags
	not tags[tag]
	msg := sprintf("%s : étiquette « %s » manquante (qui possède cette ressource ?)", [rc.address, tag])
}

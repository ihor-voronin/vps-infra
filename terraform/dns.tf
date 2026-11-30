# DNS in Cloudflare: one A record per project (projects/*.toml) → the server IP.
#
# Not proxied by Cloudflare (the "grey cloud"): traffic goes straight to the server, and Let's
# Encrypt issues certificates through the edge Caddy. The provider takes the token from
# CLOUDFLARE_API_TOKEN (scripts/terraform.py reads secrets/cloudflare.env).
provider "cloudflare" {}

data "cloudflare_zone" "zone" {
  filter = {
    name = var.cloudflare_zone
  }
}

resource "cloudflare_dns_record" "project" {
  for_each = var.projects

  zone_id = data.cloudflare_zone.zone.id
  name    = each.value.domain
  type    = "A"
  content = var.server_ip
  ttl     = 1
  proxied = false
  comment = "${each.key}: managed by Terraform (vps-infra)"
}

# The record used to be dnd-sheet's single `site` record (dnd-sheet/deploy/terraform): with the
# state copied over, Terraform renames it in the state instead of deleting and recreating it.
moved {
  from = cloudflare_dns_record.site
  to   = cloudflare_dns_record.project["dndsheet"]
}

# CAA: only Let's Encrypt may issue certificates for the zone and its subdomains: the edge Caddy's
# only ACME issuer (all live certificates are Let's Encrypt; no ACME email is set, so Caddy's
# ZeroSSL fallback is off). Any other CA must refuse. iodef: where a CA may report a refused
# request. While Universal SSL is on, Cloudflare also publishes its own CAs (comodoca.com,
# digicert.com, pki.goog, ssl.com; issue and issuewild) next to these, by itself.
locals {
  caa_records = {
    issue = "letsencrypt.org"
    iodef = "mailto:security@${var.cloudflare_zone}"
  }
}

resource "cloudflare_dns_record" "caa" {
  for_each = local.caa_records

  zone_id = data.cloudflare_zone.zone.id
  name    = var.cloudflare_zone
  type    = "CAA"
  ttl     = 1
  data = {
    flags = 0
    tag   = each.key
    value = each.value
  }
  comment = "CAA: managed by Terraform (vps-infra)"
}

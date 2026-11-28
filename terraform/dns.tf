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

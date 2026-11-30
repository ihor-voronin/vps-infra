# Mail for the zone (owner decision 2026-11-30): Cloudflare Email Routing receives it and
# forwards it to the owner's mailbox; nothing runs on the VPS. The destination address is only
# in the encrypted tfvars (this repository is public), and Cloudflare sends it a verification
# mail once: forwarding starts after the owner clicks it.
#
# Sending as @voronin.app (an SMTP relay with its own SPF include and DKIM) comes later, when
# the owner has picked the relay; so does a separate subdomain for the projects' mail.

locals {
  # Named addresses; anything else is caught by the catch-all below.
  mail_addresses = toset(["ivoronin", "postmaster", "admin"])
}

# Turns Email Routing on and adds its MX records and SPF (include:_spf.mx.cloudflare.net).
resource "cloudflare_email_routing_dns" "zone" {
  zone_id = data.cloudflare_zone.zone.id
}

resource "cloudflare_email_routing_address" "owner" {
  account_id = data.cloudflare_zone.zone.account.id
  email      = var.mail_forward_to
}

resource "cloudflare_email_routing_rule" "forward" {
  for_each = local.mail_addresses

  zone_id = data.cloudflare_zone.zone.id
  name    = "${each.key}@ to the owner (vps-infra)"
  enabled = true
  matchers = [{
    type  = "literal"
    field = "to"
    value = "${each.key}@${var.cloudflare_zone}"
  }]
  actions = [{
    type  = "forward"
    value = [cloudflare_email_routing_address.owner.email]
  }]
}

# Owner decision 2026-11-30: every other address forwards too (one-off addresses for sign-ups).
resource "cloudflare_email_routing_catch_all" "zone" {
  zone_id = data.cloudflare_zone.zone.id
  name    = "catch-all to the owner (vps-infra)"
  enabled = true
  matchers = [{
    type = "all"
  }]
  actions = [{
    type  = "forward"
    value = [cloudflare_email_routing_address.owner.email]
  }]
}

# DMARC: p=none while the reports (Cloudflare DMARC Management) show who sends as the domain,
# then p=reject (docs/platform.md § 3, «Mail»). Enabling DMARC Management in the dashboard
# created the record (2026-11-30); Terraform took it over with the import below.
import {
  to = cloudflare_dns_record.dmarc[0]
  id = "5815ba46639006b11978aa7a66430627/dbdae91428451863ec1ddcdcb8828903"
}

resource "cloudflare_dns_record" "dmarc" {
  count = var.dmarc_rua == "" ? 0 : 1

  zone_id = data.cloudflare_zone.zone.id
  name    = "_dmarc.${var.cloudflare_zone}"
  type    = "TXT"
  content = "\"v=DMARC1; p=${var.dmarc_policy}; rua=${var.dmarc_rua}\""
  ttl     = 1
  comment = "DMARC: managed by Terraform (vps-infra)"
}

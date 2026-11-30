# Mail for the zone (owner decision 2026-11-30): Cloudflare Email Routing receives it and
# forwards it to the owner's mailbox; nothing runs on the VPS. The destination address is only
# in the encrypted tfvars (this repository is public), and Cloudflare sends it a verification
# mail once: forwarding starts after the owner clicks it.
#
# Sending as @voronin.app (an SMTP relay with its own SPF include and DKIM) comes later, when
# the owner has picked the relay; so does a separate subdomain for the projects' mail.

locals {
  # Named addresses; anything else is caught by the catch-all below.
  # security@ is the Contact of every site's security.txt (edge/Caddyfile) and the CAA iodef.
  mail_addresses = toset(["ivoronin", "postmaster", "admin", "security"])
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

# Sending through Resend (owner decision 2026-11-30, region eu-west-1): DKIM signs as the domain,
# and the bounce address is on send.<domain> (Custom Return-Path), so DMARC passes on both SPF
# (relaxed) and DKIM. voronin.app is the owner's own mail (Gmail «Send mail as» over
# smtp.resend.com); notify.voronin.app is for the projects' mail, so their volume never touches
# the owner's reputation. No Resend receiving records: mail comes in through Email Routing above.
locals {
  resend_records = merge([
    for domain, dkim in {
      (var.cloudflare_zone)           = "p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCfNRYuUMn8xfufKIWRUlR08Z8hqhBSVaXu7RQchRNA36/XZvbhbzMteXNWtkmyoORWpYJCafmyFSiMoQIYEDP0lWqWPWGnbjnLOmC1iUec9NLex+nkfqmNV6kXFSPccM8i5fGfaJ/sxIPo29PW7PDwh7uzdKUflfy1Kvgu+5kScQIDAQAB"
      "notify.${var.cloudflare_zone}" = "p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC1s6ChqaUkL7W7Yqt4KLky1M7ITimyRdVHS5t99FpGlaKTV8PTm+nC3G8F2WB7r/csvbV18GlVLxdzGysAcE24ICJpTtPP/h5Y9kCxRKZYKj7ZrAYTamlsLHkOeLIC3pmQdPffUYJyRxSTwJdmqDi0JO/TQyWZld+LUNaU2kEYvQIDAQAB"
      } : {
      "${domain} dkim"  = { name = "resend._domainkey.${domain}", type = "TXT", content = "\"${dkim}\"" }
      "${domain} rsend" = { name = "rsend.${domain}", type = "CNAME", content = "rsend-euw1.forge.rmta.net" }
      "${domain} send"  = { name = "send.${domain}", type = "CNAME", content = "send.forge.rmta.net" }
    }
  ]...)
}

resource "cloudflare_dns_record" "resend" {
  for_each = local.resend_records

  zone_id = data.cloudflare_zone.zone.id
  name    = each.value.name
  type    = each.value.type
  content = each.value.content
  proxied = false
  ttl     = 1
  comment = "Resend (sending): managed by Terraform (vps-infra)"
}

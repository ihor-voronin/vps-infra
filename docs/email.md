# Mail for voronin.app

How mail to and from voronin.app works and where each piece lives (owner decisions of
2026-11-30). Built in vps-infra PRs #32, #33, #36 and #37. Nothing here runs on the VPS.

```
incoming:  sender ──MX──► Cloudflare Email Routing ──forward──► the owner's Gmail
outgoing:  Gmail «Send mail as» ivoronin@voronin.app ──SMTP──► Resend ──► recipient
projects:  app (id, stats, home, …) ──API/SMTP──► Resend (notify.voronin.app) ──► recipient
```

## Incoming: Cloudflare Email Routing

- **MX:** `route1`, `route2`, `route3.mx.cloudflare.net`, added by Email Routing
  (`cloudflare_email_routing_dns` in `terraform/email.tf`).
- **Addresses:** `ivoronin@`, `postmaster@`, `admin@`, `security@` (the sites' security.txt
  and CAA iodef; `cloudflare_email_routing_rule`) and a
  **catch-all** for every other address (`cloudflare_email_routing_catch_all`): all of them
  forward to the owner's Gmail.
- **The destination address** is only in the encrypted `secrets/terraform/terraform.tfvars`
  (`mail_forward_to`, a sensitive variable): this repository is public. Cloudflare verified it
  once by mail.
- A new named address is one more entry in `local.mail_addresses` in `terraform/email.tf`.

## Outgoing: Gmail «Send mail as» through Resend

- Gmail → Settings → Accounts and Import → «Send mail as»: `Ihor Voronin <ivoronin@voronin.app>`,
  SMTP server `smtp.resend.com`, port **465 (SSL)**, user name `resend`, password = the Resend
  API key named **«gmail»** (Sending access, limited to voronin.app).
- «When replying»: **reply from the same address the message was sent to**. A reply to mail
  that came to `ivoronin@` goes out as `ivoronin@voronin.app`.
- New mail: pick `ivoronin@voronin.app` in the «From» field.

**Not** `smtp.gmail.com` for send-as: Gmail would sign with DKIM `d=gmail.com`, which isn't
aligned with voronin.app, so DMARC fails (and with `p=reject` the mail is dropped).

## Resend

- The owner's account, region **eu-west-1** (Ireland). Free plan: **100 mails a day, 3000 a
  month, 3 domains**.
- Domains **voronin.app** and **notify.voronin.app**, both *Verified*. Custom Return-Path
  `send`, open/click tracking **off**, receiving **off** (Resend's receiving MX would replace
  Cloudflare's and break incoming mail).
- DNS records, per domain (`<domain>` = voronin.app or notify.voronin.app), all DNS only, in
  `terraform/email.tf` (`cloudflare_dns_record.resend`):

  | Type | Name | Value |
  | --- | --- | --- |
  | TXT | `resend._domainkey.<domain>` | the DKIM public key Resend shows |
  | CNAME | `rsend.<domain>` | `rsend-euw1.forge.rmta.net` |
  | CNAME | `send.<domain>` | `send.forge.rmta.net` (the return path) |

- Resend's «auto-configure with Cloudflare» isn't used: the zone's DNS is changed only through
  Terraform, or the next `terraform apply` would fight it.
- **API keys** (names only, never values in this repo): «gmail» for the owner's Gmail. Each
  project that sends mail gets its own key with Sending access limited to
  **notify.voronin.app**, kept in that project's git-crypt secrets.

## notify.voronin.app: the projects' mail

Transactional mail from the projects (id, stats, home, …) is sent from addresses on
`notify.voronin.app` (e.g. `id@notify.voronin.app`). Its volume, bounces and complaints then
never touch the reputation of the owner's own address. One Resend key per project, so one can
be revoked alone. Replies to these addresses aren't received (no MX on notify): set a
`Reply-To` if a reply is wanted.

## SPF and DMARC

- **SPF** on the apex: only `v=spf1 include:_spf.mx.cloudflare.net ~all` (Email Routing's).
  Resend needs nothing there: its bounce domain is `send.<domain>`, which is aligned with
  voronin.app under relaxed alignment, and it signs DKIM `d=<domain>`.
- **DMARC:** `_dmarc.voronin.app` = `v=DMARC1; p=none; rua=mailto:…@dmarc-reports.cloudflare.net`
  (Cloudflare DMARC Management, enabled in the dashboard; the record is in Terraform:
  `cloudflare_dns_record.dmarc`, variables `dmarc_rua`, `dmarc_policy`).
- **Mid-December 2026:** once the reports show only Resend and Cloudflare sending as the
  domain, set `dmarc_policy = "reject"` (a PR and `terraform apply`).

## What we don't do

- No mail server on the VPS (no Postfix/Dovecot): deliverability, spam and abuse are not worth
  running ourselves.
- No `smtp.gmail.com` for send-as (see above).
- No Resend receiving records.

## Diagnosing

- **A received mail:** Gmail → ⋮ → «Show original»: `SPF: PASS`, `DKIM: PASS` with
  `d=voronin.app`, `DMARC: PASS`.
- **Resend:** resend.com/domains (all records *Verified*), resend.com/logs (every sent mail,
  bounces, the key it used), resend.com/api-keys (which key was used last).
- **Cloudflare:** Email → Email Routing (rules, catch-all, the destination's status, activity
  log); Email → DMARC Management (who sends as the domain).
- **DNS:** `nslookup -type=TXT resend._domainkey.voronin.app fish.ns.cloudflare.com`, and the same
  for `rsend.` / `send.` (CNAME), `voronin.app` (MX, TXT) and `_dmarc.voronin.app`.

## Access the Cloudflare token needs

Besides DNS: Zone → **Email Routing Rules: Edit** and Account → **Email Routing Addresses: Edit**
(added 2026-11-30). DMARC Management itself is enabled in the dashboard.

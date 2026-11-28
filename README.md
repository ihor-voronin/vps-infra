# vps-infra

The shared part of the VPS that hosts several pet projects (the first one is
[dnd-sheet](https://github.com/ihor-voronin/dnd-sheet)). This repository owns the server
itself and everything the projects share. Each project owns only its app.

| Here | In each project |
| --- | --- |
| server setup: Docker, ufw, swap, sshd, cron (`terraform/`) | the image, the code, its migrations |
| DNS records for every project (`terraform/dns.tf`) | `deploy/compose.yml`: the app service only |
| the reverse proxy on :80/:443 (`edge/`, Caddy) | `deploy/site.caddy`: its Caddy site block |
| PostgreSQL 18 for all projects (`postgres/`) | `deploy/project.toml`: what the shared deploy needs |
| backups and the weekly restore check (`postgres/backup.sh`) | `deploy/secrets/`: app secrets, DB URLs, its deploy key |
| the project list (`projects/*.toml`) | `.github/workflows/deploy.yml` → `deploy-app.yml@v1` from here |
| the shared app deploy (`scripts/deploy_app.py`, `.github/workflows/deploy-app.yml`) | |

The full plan, with the reasons, the secrets model, adding and removing projects and the move
of dnd-sheet: **[docs/platform.md](docs/platform.md)**. How migrations run and how dnd-sheet and other
projects deploy, step by step: **[docs/deploys.md](docs/deploys.md)**. The database side (schema,
migrations, cutover, rollback):
[dnd-sheet/docs/database.md](https://github.com/ihor-voronin/dnd-sheet/blob/main/docs/database.md).

**Status (2026-11-28):** live. The server runs the edge Caddy from here, and dnd-sheet
deploys through `deploy-app.yml@v1` and runs on the shared PostgreSQL (the move, [docs/platform.md § 8](docs/platform.md#8-moving-dnd-sheet-here), is done except
step 6: backups to R2, postponed by the owner). **Terraform runs only from this
repository.**

## Buttons

Each opens the workflow's page; **Run workflow** there starts it (only from `main`, only for
the owner). What every button and every platform step does, how to start them from `gh`,
and who can: **[docs/buttons.md](docs/buttons.md)**.

[![Deploy platform](https://img.shields.io/badge/%E2%96%B6-Deploy%20platform-2ea44f)](https://github.com/ihor-voronin/vps-infra/actions/workflows/deploy.yml)
[![Terraform plan](https://img.shields.io/badge/%E2%96%B6-Terraform%20plan-844FBA)](https://github.com/ihor-voronin/vps-infra/actions/workflows/terraform-plan.yml)
[![CI](https://github.com/ihor-voronin/vps-infra/actions/workflows/ci.yml/badge.svg)](https://github.com/ihor-voronin/vps-infra/actions/workflows/ci.yml)

| Button | What it does |
| --- | --- |
| Deploy platform | `scripts/deploy_platform.py`: pick `all` or one step (`edge`, `keys`, `postgres`, `databases`, `cron`). **Dry-run is ticked by default**: untick it to apply |
| Terraform plan | what Terraform would change in the bootstrap and DNS, in the run's summary. Nothing changes. Apply stays on the owner's machine (`python scripts/terraform.py apply`, then commit the state) |

A project's own buttons (Deploy, Rollback) live in its repository and call
`deploy-app.yml@v1` from here.

## Layout

```
terraform/            bootstrap over SSH + DNS; state in secrets/terraform (git-crypt)
edge/                 Caddy: compose.yml, Caddyfile (imports sites/*.caddy)
postgres/             compose.yml, postgresql.conf, pg_hba.conf, create-project.sql, backup.sh
projects/<slug>.toml  one file per project: domain, database, deploy key (public half)
scripts/
  deploy_platform.py  postgres + edge + project databases + cron + authorized_keys
  deploy_app.py       the deploy every project runs (through deploy-app.yml)
  new_project_secrets.py  DB passwords for a project: writes both copies (here and in the project)
  check_secrets_encrypted.py  pre-commit/CI: secrets/ only ever reaches git encrypted
tests/                deploy-script tests, the PostgreSQL isolation test, Caddy validation
secrets/              git-crypt: SSH key, Cloudflare token, Terraform state, DB passwords
```

## Everyday commands

```bash
python scripts/deploy_platform.py --dry-run        # what the platform deploy would do
python scripts/deploy_platform.py                  # postgres, edge, databases, cron, keys
terraform -chdir=terraform plan                    # bootstrap + DNS (CLOUDFLARE_API_TOKEN set)
python scripts/new_project_secrets.py myproj --app-repo ../myproj --url-env MYPROJ_DATABASE_URL
bash tests/postgres_isolation.sh                   # roles and privileges, in throwaway containers
python -m pytest tests -q                          # deploy scripts
```

## First setup of this repository (owner)

1. Create `ihor-voronin/vps-infra` (public) on GitHub, **empty** (no README, licence or
   .gitignore). Push this local repository's `main` once: it's the initial commit, so there's
   nothing to review it against. From then on, work through PRs.
2. ~~`git-crypt init`, `add-gpg-user`~~ (done). Add the `GIT_CRYPT_KEY` Actions secret:
   the base64 of `git-crypt export-key` (exported once to `local/`, which is gitignored),
   as in dnd-sheet's docs/ci.md. Then delete the local copy.
3. Import the three rulesets from `.github/rulesets/` (Settings → Rules → Rulesets → New
   ruleset → Import a ruleset): only the owner merges into `main` and moves `v*` tags
   ([docs/platform.md § 5](docs/platform.md#rules-only-the-owner-merges)). Tag `v1` once the
   first project deploys through `deploy-app.yml`.
4. ~~Move the secrets from dnd-sheet~~ (done, docs/platform.md § 8, step 1).

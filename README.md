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

**Status (2026-11-28):** a skeleton, not applied. git-crypt is on (the owner's GPG key), and
`secrets/` holds what moved from dnd-sheet: the SSH key, the Cloudflare and RackNerd
credentials, and the Terraform vars and state. `terraform plan` here shows the expected
diff: the DNS record is renamed by the `moved` block (only its comment changes) and the
bootstrap reruns. **From now on Terraform runs only from this repository.** Applying
dnd-sheet's `deploy/terraform` with its old copy of the state would fight this one. Nothing
from here has been applied or deployed yet.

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

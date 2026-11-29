# Several projects on one VPS: repositories, secrets and deploys

Why this repository exists, what it owns, how the server and each project get deployed, and
how to add or remove a project. The database itself (schema, migrations, cutover, rollback)
is in [dnd-sheet/docs/database.md](https://github.com/ihor-voronin/dnd-sheet/blob/main/docs/database.md)
and its ADR 0006.

Owner decisions (2026-11-28): a separate public repository `ihor-voronin/vps-infra` with
git-crypt; PostgreSQL 18; **database passwords kept in git-crypt in both repositories**
(this one and the project's).

## 1. Why a separate repository

Before this, dnd-sheet owned the whole server: `deploy/terraform` (bootstrap, firewall,
swap, DNS, the Terraform state), Caddy on ports 80/443 in its own compose, the SSH key, the
Cloudflare token. A second project can't live with that:

- **Ports 80/443 can be bound once.** Every web app needs the same reverse proxy, so Caddy
  can't belong to one of them.
- **Shared things change for shared reasons.** A Postgres upgrade or a firewall rule isn't a
  dnd-sheet PR, and a dnd-sheet deploy (`--remove-orphans`) must never be able to touch them.
- **Secrets would be copied around.** Each project would need the Cloudflare token, the root
  key and the Postgres superuser password.

## 2. Who owns what

```
vps-infra (this repository, public, git-crypt)
├─ terraform/        bootstrap.sh, dns.tf (records for every project), state in secrets/
├─ edge/             Caddy: compose.yml, Caddyfile (`import sites/*.caddy`)
├─ postgres/         compose.yml, postgresql.conf, pg_hba.conf, create-project.sql, backup.sh
├─ projects/         <slug>.toml: domain, database yes/no, public deploy key
├─ scripts/          deploy_platform.py, deploy_app.py (shared by every project), new_project_secrets.py
├─ .github/workflows ci.yml, deploy.yml (manual), deploy-app.yml (reusable, called by projects)
└─ secrets/          root SSH key, Cloudflare token, Terraform state, superuser and project DB passwords

each project (dnd-sheet, …)
├─ Dockerfile, code, migrations
├─ deploy/compose.yml      the app service only; networks `edge` and `pg` are external
├─ deploy/site.caddy       its Caddy site block (domain, headers, cache rules)
├─ deploy/project.toml     slug, image, health checks, migrate command, which files go where
├─ deploy/secrets/         app secrets, database.env (app URL), migrate.env (owner URL), its deploy key
└─ .github/workflows/deploy.yml   → uses: ihor-voronin/vps-infra/.github/workflows/deploy-app.yml@v1
```

- **One owner per path on the server.** This repo owns `/opt/edge`, `/opt/pg`, cron, ufw,
  sshd, `authorized_keys` and DNS. A project owns `/opt/<slug>`,
  `/opt/edge/sites/<slug>.caddy` and its database's schema.
- **One slug everywhere:** the database, the roles (`<slug>`, `<slug>_app`), `/opt/<slug>`,
  the compose project, the container prefix and the site file. The domain is usually
  `<slug>.voronin.app`; dnd-sheet keeps `dnd.voronin.app`.
- **Names of new projects** (owner decision 2026-11-29). One short name is the subdomain and
  the slug, and the repository carries the domain with a `voronin.app.` prefix:

  | What | Rule | id.voronin.app |
  | --- | --- | --- |
  | Repository, local folder | `voronin.app.<name>` | `ihor-voronin/voronin.app.id` |
  | Domain | `<name>.voronin.app` | `id.voronin.app` |
  | Slug (`projects/<slug>.toml`, database, roles, `/opt`, compose) | `<name>` | `id`, roles `id` / `id_app` |
  | Containers | `<slug>-<role>` | `id-zitadel`, `id-login`, `id-bridge` |
  | Env variables | `<SLUG>_…` | `ID_…` |
  | Telegram bot | `@voronin_<slug>_bot`, shown as «<Назва> · voronin.app» | `@voronin_id_bot` |

  Exceptions, kept as they are: `dnd-sheet` (slug `dndsheet`, domain `dnd.voronin.app`) and
  this repository, `vps-infra`.
- **Shared code is versioned, not copied.** Projects call `deploy-app.yml@v1`, and that
  workflow checks out `scripts/deploy_app.py` at the same tag. A fix lands here once, and a
  project picks it up when it moves its tag.

## 3. On the server

```
/opt/edge      compose project "edge": Caddy :80/:443; network edge
   Caddyfile   global options, `import sites/*.caddy`, bare IP → redirect
   sites/      dndsheet.caddy, <next>.caddy …   (written by each project's deploy)
/opt/pg        compose project "pg": PostgreSQL 18; network pg; no published port
   backups/    nightly dumps of every database
/opt/dndsheet  compose project "dndsheet": app; networks edge + pg (both external)
/opt/<next>    the same shape
```

- Two networks with different jobs. Caddy and the apps share `edge`, and the apps and
  Postgres share `pg`. Caddy never sees the database, and the database never sees the
  internet.
- Each app compose sets `mem_limit`. The limits of every app, plus Postgres (512 MB), plus
  Caddy, must stay under RAM minus ~300 MB for the OS and Docker (2.4 GiB on the current box).

## 4. Secrets

| Secret | Lives in (git-crypt) | Used by |
| --- | --- | --- |
| root SSH key for platform work | `secrets/ssh/` here | Terraform, `deploy_platform.py` |
| one SSH deploy key **per project** | private half: the project's `deploy/secrets/ssh/`; public half: `projects/<slug>.toml` | that project's deploy |
| Cloudflare token, Terraform state and vars | `secrets/` here | Terraform only |
| Postgres superuser password | `secrets/postgres.env` here → `/opt/pg/.env` | administration only |
| a project's DB passwords | **both**: `secrets/projects/<slug>.env` here, and the project's `deploy/secrets/database.env` + `migrate.env` | here: create and update the roles; there: connect and migrate |
| app secrets (bot tokens, …) | the project's `deploy/secrets/` | the app |
| R2 / backup ping tokens | `secrets/backup.env` here | backups |

**The DB passwords have two copies, so they are only ever written by one script:**

```bash
python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --url-env DNDSHEET_DATABASE_URL
```

It generates the owner and app passwords once, and writes:

- here: `secrets/projects/dndsheet.env` (`OWNER_PASSWORD`, `APP_PASSWORD`);
- in the project: `deploy/secrets/database.env` (`DNDSHEET_DATABASE_URL=` with the app role)
  and `deploy/secrets/migrate.env` (the same variable with the owner role).

It refuses to overwrite either copy, unless `--rotate` is given. Then commit both repositories.

**Rotation:** `--rotate`, commit both, run the platform deploy (`ALTER ROLE … PASSWORD`),
then the project deploy right after. Connections that are already open stay
authenticated, so the app keeps working in between. Only new connections need the new
password.

**If the copies drift**, the project's deploy fails at its migration step with an
authentication error, before the new app starts. The fix is to run the script with
`--rotate`.

**SSH keys:** anyone who can run `docker` on the host is effectively root, so separate Linux
users per project wouldn't isolate projects from each other. Separate keys still pay off.
Each one is revoked alone (removing `deploy_key` from the project file), and
`authorized_keys` comments say whose key it is.

## 5. Deploys

### Platform (`scripts/deploy_platform.py`; rare, by hand or the manual `deploy.yml`)

Terraform runs first, separately and by hand (`terraform -chdir=terraform plan/apply`), for
bootstrap and DNS. Then `deploy_platform.py` runs, stateless, in this order:

1. `/opt/pg`: upload compose, configs and `.env`, `docker compose up -d`, wait for healthy.
2. Every project with `database = true`: run `create-project.sql` with its passwords from
   `secrets/projects/<slug>.env`. It's idempotent: roles, database and grants are brought up
   to date, and passwords are reset to the committed ones.
3. `/opt/edge`: upload compose and Caddyfile, `docker compose up -d`, `caddy validate`,
   then `caddy reload`.
4. `authorized_keys`: the managed block (between markers) gets the project deploy keys.
   Lines outside the block are left alone.
5. Cron: `/etc/cron.daily/pg-backup`, `/etc/cron.weekly/pg-restore-check`.

`--dry-run` prints every step and touches nothing. The **Deploy platform** button runs the
same script, one step or all: [buttons.md](buttons.md#deploy-platform).

### A project (every merge to main)

The project's `deploy.yml` calls `deploy-app.yml@v1`, which builds the image (with the
project's git-crypt key, so the image may contain encrypted content) and runs
`scripts/deploy_app.py --project deploy/project.toml`:

1. **Checks the platform.** Networks `edge` and `pg` exist, and if the project declares
   `migrate`, its database exists. Otherwise it stops with "run the platform deploy" or "add
   projects/<slug>.toml".
2. Ships the image if its id changed (`docker save` → `docker load`, as today).
3. Writes `/opt/<slug>/compose.yml` and the env files listed in `project.toml`
   (mode 600).
4. **Migrates.** `migrate.env` goes to a temporary file. Then `docker run --rm --network pg
   --env-file <tmp> <image> <migrate command>` runs, and the file is deleted. The owner
   password never stays on disk. A failure stops the deploy, and the old app keeps running.
5. `docker compose -p <slug> up -d --remove-orphans`. It can only touch that project's
   containers.
6. Writes `/opt/edge/sites/<slug>.caddy`, then runs `caddy validate` and `caddy reload`. An
   invalid file is removed again, and Caddy keeps serving the old config for every site.
7. Waits for the container to be healthy and for the public health URL.

If any of steps 2–7 fails, it rolls back to what ran before (the `:previous` image and
`/opt/<slug>/previous/`, set aside right after step 1): [deploys.md § 1](deploys.md#what-a-failure-does).

`concurrency: deploy-<slug>` per project. Two projects may deploy at the same time: their
files don't overlap, Caddy serializes reloads, and migrations lock per database.

**Image transport** stays `docker save | scp` (no registry, no new credentials). With three
or more projects a private GHCR package saves CI time.

### CI here

`ci.yml`: pre-commit (shellcheck, shfmt, ruff, terraform fmt, trufflehog,
secrets-encrypted); `terraform validate`; `caddy validate` of the edge Caddyfile with the
site files from `tests/fixtures/sites/`; `tests/postgres_isolation.sh` (real configs, two
provisioned projects, every privilege check); and `pytest tests` for the deploy scripts.

### Rules: only the owner merges

Three rulesets in `.github/rulesets/`, the same model as dnd-sheet's (its docs/ci.md,
"Rules for main"). GitHub applies all of them, and a bypass in one doesn't lift another.

| Ruleset | What it does |
| --- | --- |
| `main.json` | main changes only through a PR; required checks `pre-commit`, `terraform`, `caddy`, `postgres`, `scripts`; the branch up to date with main; conversations resolved; squash only, linear history; no force-push or deletion. Nobody bypasses it, the owner included |
| `main-merge.json` | blocks every update of main; the only bypass is the Repository admin role, and only through a PR. In a personal repository the owner is the only admin, so only the owner merges, and only a PR that passed `main.json` |
| `release-tags.json` | only the admin creates, moves or deletes `v*` tags. Every project runs `deploy-app.yml@v1` with its own secrets, so whoever can move `v1` can run code with them |

To apply them: Settings → Rules → Rulesets → New ruleset → Import a ruleset, once per file.
When a file changes (a new CI job), edit the existing ruleset to match.

## 6. Adding a project

1. In the project: generate a deploy key (`ssh-keygen -t ed25519 -C <slug>-deploy -f
   deploy/secrets/ssh/deploy_ed25519`). Its `deploy/compose.yml` gives every service a
   `mem_limit` and rotated logs (`logging: json-file`, `max-size: "10m"`, `max-file: "3"`):
   Docker's default keeps a container's log unbounded until the container is recreated.
2. Here, in a PR: `projects/<slug>.toml` (slug, domain, `database = true`, `deploy_key` =
   the public half). If it has a database, run `new_project_secrets.py`. Merge, run
   `terraform apply` (the DNS record), then the platform deploy (database, roles, key).
3. In the project: `deploy/compose.yml` (app only, `edge` and `pg` external, `mem_limit`),
   `deploy/site.caddy`, `deploy/project.toml`, `deploy/secrets/server.toml` (host, user,
   port), and `deploy.yml` calling `deploy-app.yml@v1`. Migrations use any tool, as the
   owner role, with the history kept in its own database.
4. First deploy. Check `/healthz`, a backup the next morning, and the restore check at the
   end of the week.

**Protection, the same in every repository** (owner decision 2026-11-29; dnd-sheet,
vps-infra and voronin.app.id have it):

- `.github/rulesets/main.json`: main changes only through a PR whose required checks are that
  repository's CI jobs, up to date with main, conversations resolved, squash only, linear
  history, no force-push or deletion. Nobody bypasses it.
- `.github/rulesets/main-merge.json`: blocks every update of main; the only bypass is the
  Repository admin role (`actor_id` 5), through a PR only. Only the owner merges.
- `.github/rulesets/release-tags.json`: only where the repository has `v*` tags (here).
- Import each file once: Settings → Rules → Rulesets → New ruleset → Import a ruleset.
- The deploy environment (`production`; `platform` here) has **no required reviewers**: only
  the owner can merge into main, so a second approval adds nothing. It keeps the rule
  "deploys from main only".

About an hour of wiring once the platform exists.

## 7. Removing a project

1. A fresh dump on top of last night's, kept 90 days.
2. On the server: `docker compose -p <slug> down` in `/opt/<slug>`, then remove
   `/opt/edge/sites/<slug>.caddy` and reload Caddy.
3. Here: delete `projects/<slug>.toml` and `secrets/projects/<slug>.env`. `terraform apply`
   removes the DNS record, and the platform deploy removes the key. Dropping the database
   and roles stays manual on purpose: `DROP DATABASE <slug>; DROP ROLE <slug>_app; DROP ROLE <slug>;`.

## 8. Moving dnd-sheet here

| # | Step | Downtime | Effort |
| --- | --- | --- | --- |
| 1 | **Done 2026-11-28** except the Actions secret. This repository on GitHub, git-crypt, the `GIT_CRYPT_KEY` secret. Copy from dnd-sheet: `ssh/`, `cloudflare.env`, `racknerd.env`, `terraform/terraform.tfvars` and `terraform.tfstate` into `secrets/`. `terraform plan` here must show **no DNS change** (a `moved` block maps the old resource) and only a bootstrap rerun | none | 2–3 h |
| 2 | **Done 2026-11-28.** `terraform apply` (the new bootstrap is idempotent: it adds `/opt/edge`, `/opt/pg`, keeps everything else) | none | 0.5 h |
| 3 | **Done 2026-11-28** (~5 s down, the certificate moved with the volume). Edge: copy the `dndsheet_caddy-data` volume into `edge-caddy-data` (certificates move with it). Stop dnd-sheet's Caddy, `deploy_platform.py` starts the edge one with `sites/dndsheet.caddy` | ~10 s | 2 h |
| 4 | **Done 2026-11-28** on the server; dnd-sheet's PR and the `v1` tag finish it. dnd-sheet: `deploy/compose.yml` without Caddy, on `edge`; `site.caddy`, `project.toml`, a new deploy key; `deploy.yml` → `deploy-app.yml@v1`. Old key removed from `authorized_keys` | ~5 s | 2–3 h |
| 5 | **Done 2026-11-28** (`/opt/pg/data` belongs to uid 70, fixed in the bootstrap). PostgreSQL: `secrets/postgres.env`, `new_project_secrets.py dndsheet`, platform deploy. dnd-sheet's `project.toml` gets `migrate`; the app still runs on SQLite (`database.env` isn't in its `env_file` yet) | none | 2 h |
| 6 | Backups: `backup.env` (R2 token, ping URL), cron; a restore check | none | 2–3 h |
| 7 | **Done 2026-11-28** (16:42–16:43 UTC, about a minute down; rehearsed first on a live snapshot). Data cutover (dnd-sheet docs/database.md § 4): `database.env` into the app's `env_file`, copy and verify, deploy | ~5 min | 1 h |
| 8 | **Done 2026-11-28.** Also gone from the server: dnd-sheet's old `Caddyfile`, network `dndsheet_default`, volumes `dndsheet_caddy-*`. Remove from dnd-sheet what moved: `deploy/terraform`, `deploy/postgres`, `cloudflare.env`, `racknerd.env`, the old key | none | 1 h |
| | **Total** | | **≈ 2 days** |

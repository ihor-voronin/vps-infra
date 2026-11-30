# How migrations run, how dnd-sheet deploys, how other projects deploy

The concrete sequences behind [platform.md](platform.md) § 5: what runs where, in which
order, with which role, and what happens when a step fails.

## 1. Migrations

### Who runs them, when, as whom

```
merge to main ─► project CI green ─► deploy-app.yml (in the project's repository)
                                       │
                                       ├─ build the new image
                                       ├─ ship it to the server
                                       ├─ MIGRATE: docker run --rm --network pg --env-file <owner URL> <new image> <migrate command>
                                       │           (the old version of the app is still serving)
                                       ├─ docker compose up -d   ← the new version starts only after a successful migration
                                       └─ caddy reload, health checks
```

- **The deploy runs migrations, never the app.** The app connects as `<slug>_app`, which
  can't run DDL at all. Migrations connect as `<slug>`, the owner of the schema. Its URL is in
  the project's `deploy/secrets/migrate.env`. It's copied to the server only for the
  one-shot container and deleted right after, so it never reaches the app's environment.
- **The migrations are inside the image**, so code and migrations always match. The
  command comes from `project.toml` (`migrate = [...]`). The script doesn't care what tool it
  is.
- **One runner per project at a time.** GitHub Actions has `concurrency: deploy-<slug>`, and
  the migration tool's own lock comes on top: dnd-sheet takes a PostgreSQL advisory lock,
  and Alembic or Prisma rely on the same database. Different projects never wait for each
  other, because each one has its own database.
- **Each project keeps its own history in its own database:** dnd-sheet uses
  `schema_migrations`, Alembic `alembic_version`, Prisma `_prisma_migrations`, dbmate
  `schema_migrations`. Nothing is shared, so nothing needs coordinating.
- **The database and the roles aren't migrations.** The platform creates them
  (`create-project.sql`), and a project's migrations start from an empty `public` schema
  that the owner role owns.

### What a failure does

Before it changes anything, the deploy sets aside what runs now: the image is tagged
`<name>:previous`, and `compose.yml`, `IMAGE_ID`, the env files and the site file are
copied to `/opt/<slug>/previous/`. If any later step fails, it **rolls back**: puts those
back, reloads Caddy, runs `up -d` again and waits for health. The job still fails, and its
error ends with "rolled back: the previous version is running and healthy" (or says that
the previous version isn't healthy either, or that a first deploy has nothing to go back to).

| Fails | Result |
| --- | --- |
| a migration | rollback before `up -d`: the old app never stopped. Each dnd-sheet migration file is one transaction, so a failed one leaves nothing behind |
| the new app doesn't become healthy | rollback: the previous image runs again. The schema stays migrated (nothing is undone), which is why migrations must stay compatible with the previous version (below) |
| `caddy validate` | the previous site file is put back, then the rollback. Every site keeps working |

A release that deployed fine but turns out wrong goes back with the project's **Rollback**
button (its `rollback.yml`, `deploy-app.yml` with `action: rollback`, or
`deploy_app.py --rollback`). Nothing is built or uploaded: the running release and the
previous one swap places, so pressing it again goes forward. Migrations aren't undone.

Without the button, the same rollback by hand is (the deploy left `previous/` and the
`:previous` image):

```sh
cd /opt/<slug> && cp -p previous/compose.yml previous/IMAGE_ID previous/.env . \
  && docker tag <name>:previous <name>:local \
  && DEPLOY_IMAGE=<name>:local docker compose -p <slug> -f compose.yml up -d
cp -p previous/site.caddy /opt/edge/sites/<slug>.caddy \
  && docker exec edge-caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

### The rule that makes this safe: expand, then contract

Between the migration and `up -d` the **old** version of the app runs against the **new**
schema. A rollback (redeploying the previous image) does the same. So a migration may only
add things the old code ignores:

1. **expand**: add a nullable column or a new table, and deploy code that writes both the
   old and the new shape;
2. backfill in batches if needed (a separate migration or a one-off command);
3. **contract**: one release later, drop the old column, once no running version reads it.

Renaming a column is add, copy, switch, drop: three releases, never one. There are no "down"
migrations. A mistake is fixed by the next migration, and a disaster by last night's dump.

Long-running DDL: the app role has `statement_timeout=30s`, the owner role has none. A
migration that touches a busy table should start with `SET lock_timeout = '5s'`, so it fails
fast instead of queueing every request behind its lock.

### dnd-sheet in particular

- Files: `backend/src/dndsheet/db/migrations/NNNN_snake_case.sql`, shipped in the wheel.
- Command: `python -m dndsheet.db migrate`. It takes an advisory lock, runs each file in its
  own transaction, and records it in `schema_migrations` with a SHA-256. An applied file
  that was edited stops the run.
- The app checks on start that every migration it knows is applied, and refuses to start
  otherwise. A newer migration in the database than in the image is fine (a rollback).
- Tested in dnd-sheet's CI against a `postgres:18.x` service: each test migrates a fresh
  schema.
- The migrations ran on deploy before the data cutover too, so on cutover day
  (2026-11-28) the schema was already there. The app has run on PostgreSQL since.

## 2. Deploying dnd-sheet (after the move, docs/platform.md § 8)

### Files in dnd-sheet

`deploy/project.toml`:

```toml
slug = "dndsheet"
image = "dndsheet:local"
compose = "deploy/compose.yml"
site = "deploy/site.caddy"
container = "dndsheet-app"
health_url = "https://dnd.voronin.app/healthz"
server = "deploy/secrets/server.toml"        # host, user, port
ssh_key = "deploy/secrets/ssh/deploy_ed25519" # dnd-sheet's own deploy key
migrate = ["python", "-m", "dndsheet.db", "migrate"]
migrate_env = "deploy/secrets/migrate.env"    # DNDSHEET_DATABASE_URL with the owner role

[files]                                       # → /opt/dndsheet/<name>, mode 600
".env" = "deploy/secrets/prod.env"
"database.env" = "deploy/secrets/database.env"  # DNDSHEET_DATABASE_URL with the app role
```

`deploy/compose.yml` (no Caddy any more):

```yaml
services:
  app:
    image: ${DEPLOY_IMAGE:-dndsheet:local}
    container_name: dndsheet-app
    env_file: [.env]                 # cutover day: [.env, database.env]
    environment:
      DNDSHEET_DATA_DIR: /app/var
      DNDSHEET_CONTENT_DIR: /app/content
      DNDSHEET_SPA_DIST: /app/frontend/dist
    volumes:
      - /opt/dndsheet/var:/app/var   # DNDSHEET_DATA_DIR (no SQLite since the cutover)
    mem_limit: 768m                  # WeasyPrint peaks; swap absorbs the rest
    logging:                         # rotated: at most 3 × 10 MB, like every container here
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
    networks: [edge, pg]
    restart: unless-stopped
networks:
  edge: { external: true }
  pg: { external: true }
```

`deploy/site.caddy` is today's `Caddyfile.tftpl` block, unchanged apart from
`reverse_proxy dndsheet-app:8000`. Every site block also has `import status <slug>`
(`import status dndsheet` here): the brand's 502/503/504 pages and «updating» while a
deploy restarts the app ([platform.md § 3](platform.md#status-pages-when-the-app-cant-answer)).

**A project that uses Valkey** (queues, cache; [platform.md § 3](platform.md#valkey-queues-cache-locks-pubsub))
adds three things, after `valkey_db = N` and `new_project_secrets.py --valkey-url-env` here:

```toml
[files]
"valkey.env" = "deploy/secrets/valkey.env"     # <SLUG>_VALKEY_URL=redis://<slug>:…@kv:6379/<N>
```

```yaml
    env_file: [.env, database.env, valkey.env]
    networks: [edge, pg, kv]
networks:
  kv: { external: true }
```

Cache keys get a TTL (`SET … EX`); queue keys don't, so they are never evicted.

`.github/workflows/deploy.yml`:

```yaml
on:
  workflow_run: { workflows: [CI], types: [completed], branches: [main] }
  workflow_dispatch:
concurrency: { group: deploy-dndsheet, cancel-in-progress: false }
jobs:
  deploy:
    if: >-
      (github.event_name == 'workflow_run' && github.event.workflow_run.conclusion == 'success'
        && github.event.workflow_run.event == 'push')
      || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main')
    uses: ihor-voronin/vps-infra/.github/workflows/deploy-app.yml@v1
    with:
      platform-ref: v1
      ref: ${{ github.event.workflow_run.head_sha || github.sha }}
      target: runtime
      url: https://dnd.voronin.app
      git-sha: true   # --build-arg GIT_SHA=<the deployed commit>: the release in error reports
    secrets: inherit
```

Optional build inputs: `git-sha: true` passes `GIT_SHA` (the full sha of the commit being
deployed) to `docker build`; the Dockerfile picks it up with `ARG GIT_SHA=`. `build-args`
takes more `KEY=value` lines. Never secrets: build args stay readable in the image history.

### What happens on a merge to main

1. dnd-sheet CI (as today, plus the Postgres service) goes green on `main`.
2. Its `deploy.yml` calls `deploy-app.yml@v1`. That checks out dnd-sheet and
   `vps-infra@v1`, unlocks dnd-sheet's git-crypt (secrets and the book corpus), and builds
   `dndsheet:local`.
3. `deploy_app.py` checks that the networks `edge` and `pg` and the database `dndsheet`
   exist. Then it ships the image if it's new, writes `/opt/dndsheet/compose.yml`, `.env` and
   `database.env`, runs `python -m dndsheet.db migrate` as `dndsheet`, runs
   `docker compose -p dndsheet up -d`, writes `/opt/edge/sites/dndsheet.caddy`, validates
   and reloads Caddy, and waits for `dndsheet-app` to be healthy and `/healthz` to answer.

By hand from Windows, if CI is unavailable, the same script runs:

```powershell
docker compose build app
python ..\vps-infra\scripts\deploy_app.py --project deploy\project.toml
```

The second command replaces today's `deploy.ps1`. Add `--dry-run` to only print the steps.

## 3. Deploying other projects

The same reusable workflow and the same script, with that project's `project.toml`. What
changes from project to project is only the data in those files:

| | dnd-sheet (Python) | a Node example | a static site |
| --- | --- | --- | --- |
| image | `dndsheet:local` | `notes:local` | `landing:local` (Caddy or nginx with the files baked in) |
| migrate | `python -m dndsheet.db migrate` | `npx prisma migrate deploy` (or `dbmate up`) | none: no `migrate`, no database |
| `migrate_env` | `DNDSHEET_DATABASE_URL` (owner) | `DATABASE_URL` (owner) | — |
| networks | `edge`, `pg` | `edge`, `pg` | `edge` only |
| `projects/<slug>.toml` | `database = true` | `database = true` | `database = false` |

Two options of `project.toml` for projects whose migration needs more than the owner's URL
(voronin.app.id runs `zitadel init schema` and `zitadel setup` there):

- **`migrate_env` may be a list.** The files are concatenated in order into the one env file
  the migrate container gets (and that is deleted right after). The owner's URL keeps its own
  file, written by `new_project_secrets.py`, so a `--rotate` can't lose the other values.
- **`migrate_state = true`** mounts `/opt/<slug>/state` (created with mode 700) at `/state` in
  the migrate container, which then runs as root. It's for what the migration writes once and
  the app reads later (ZITADEL's first PATs). A rollback leaves the folder alone.

The life of a new project, end to end:

1. **Once, in vps-infra** (a PR): add `projects/notes.toml` (domain, `database = true`, the
   public deploy key), and run `python scripts/new_project_secrets.py notes --app-repo
   ../notes --url-env DATABASE_URL`, which writes the passwords into both repositories.
   Commit both. Merge here, then run `scripts/terraform.py apply` (the DNS record) and the
   platform deploy (the database `notes`, roles `notes` and `notes_app`, the key in
   `authorized_keys`).
2. **Once, in the project:** `deploy/compose.yml`, `deploy/site.caddy`,
   `deploy/project.toml`, `deploy/secrets/{server.toml,ssh/,database.env,migrate.env}`
   under its own git-crypt, the `GIT_CRYPT_KEY` Actions secret, and a `deploy.yml` like
   dnd-sheet's.
3. **Every merge to main:** build, ship, migrate as `notes`, `up -d`, reload Caddy, check
   health. Nothing in vps-infra runs, and nothing of dnd-sheet is touched.

### When the platform deploy runs

Only when something shared changes:

- a new or removed project;
- a Postgres minor or major upgrade;
- `postgresql.conf` or `pg_hba.conf`;
- the edge Caddyfile;
- backups;
- a rotated password (`--rotate`).

It never runs on a project's merge. In the other direction, a project deploy can't change
anything shared: it writes only `/opt/<slug>` and its own site file, and runs DDL only in
its own database.

### Upgrading the shared deploy

A fix to `deploy_app.py` or `deploy-app.yml` lands here and gets a new tag (`v1.1`, or
`v2` for a breaking change in `project.toml`). Each project moves `uses: …@v1` and
`platform-ref: v1` when it's ready. Until then it keeps deploying with the version it had.

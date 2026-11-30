# Buttons: what each one does, how to press it, who can

Every button is a GitHub Actions workflow with `workflow_dispatch`. It runs only from `main`
and only for the repository's owner (see [Who can press them](#who-can-press-them)).

| Button | Repository | Workflow | Changes the server? |
| --- | --- | --- | --- |
| [Deploy platform](https://github.com/ihor-voronin/vps-infra/actions/workflows/deploy.yml) | vps-infra | `deploy.yml` | only with dry-run unticked |
| [Terraform plan](https://github.com/ihor-voronin/vps-infra/actions/workflows/terraform-plan.yml) | vps-infra | `terraform-plan.yml` | never |
| [Deploy](https://github.com/ihor-voronin/dnd-sheet/actions/workflows/deploy.yml) | dnd-sheet (each project) | `deploy.yml` → `deploy-app.yml@v1` | yes |
| [Rollback](https://github.com/ihor-voronin/dnd-sheet/actions/workflows/rollback.yml) | dnd-sheet (each project) | `rollback.yml` → `deploy-app.yml@v1` | yes |

## How to press them

**In GitHub.** Open the link above, or Actions → the workflow in the left column. Then
**Run workflow**, keep the branch `main`, fill the inputs, **Run workflow**. The run opens
below the button. Its log and summary show what happened.

**From a terminal**, with the [GitHub CLI](https://cli.github.com/) signed in as the owner:

```sh
gh workflow run deploy.yml -R ihor-voronin/vps-infra -f steps=edge -f dry-run=true
gh workflow run deploy.yml -R ihor-voronin/vps-infra -f steps=keys -f dry-run=false
gh workflow run terraform-plan.yml -R ihor-voronin/vps-infra
gh workflow run deploy.yml -R ihor-voronin/dnd-sheet
gh workflow run rollback.yml -R ihor-voronin/dnd-sheet
gh run watch -R ihor-voronin/dnd-sheet          # follow the run just started
```

**Without GitHub** (CI down), the same scripts run from the owner's machine with the
repositories unlocked (`git-crypt unlock`):

```powershell
python scripts\deploy_platform.py --steps edge --dry-run     # in vps-infra
python scripts\terraform.py plan                             # in vps-infra
.\deploy\deploy.ps1                                          # in dnd-sheet: build and deploy
python ..\vps-infra\scripts\deploy_app.py --project deploy\project.toml --rollback   # in dnd-sheet
```

## Deploy platform

`scripts/deploy_platform.py`. Inputs: **what to deploy** (a list) and **dry-run** (ticked by
default). With dry-run it prints every command and file it would write and touches
nothing; a secret that's missing or still encrypted is replaced by a placeholder. Untick it
to apply. Every step brings the server to what's in `main`, so running one twice changes
nothing the second time.

| Choice | What it does on the server | When to press it | Downtime |
| --- | --- | --- | --- |
| `all` | the six steps below, in this order: postgres, databases, valkey, edge, keys, cron | after a change to several of them | as the steps |
| `edge` | writes `/opt/edge/compose.yml`, `Caddyfile` and `.env` (the server IP, the default site for the bare IP), `docker compose up -d`, `caddy validate`, `caddy reload`. The projects' site files in `/opt/edge/sites/` stay as their deploys wrote them | `edge/` changed: a global Caddy option, the Caddy image, a new default site | none for a config change (reload). A new image or compose change recreates the container: seconds for every site |
| `keys` | rewrites only the managed block of `/root/.ssh/authorized_keys` with the `deploy_key` of every `projects/*.toml`. Lines outside the block (the platform key) stay. Refuses to write an empty file | a project added, removed, or its deploy key rotated | none |
| `postgres` | writes `/opt/pg/`: compose, `postgresql.conf`, `pg_hba.conf`, `create-project.sql`, `backup.sh`, `.env` with the superuser password from `secrets/postgres.env`. `docker compose up -d`; a restart if `postgresql.conf` changed, `pg_reload_conf()` if only `pg_hba.conf` did; waits for healthy | the PostgreSQL configs or image changed | none for `pg_hba.conf`. A changed `postgresql.conf`, compose or image restarts it: seconds for every database |
| `databases` | for every project with `database = true`: `create-project.sql` with the passwords from `secrets/projects/<slug>.env`. Creates or updates the two roles, the database and the grants, and resets the passwords to the committed ones | a new project with a database; rotated passwords | none |
| `valkey` | writes `/opt/kv/`: compose, `valkey.conf`, and `users.acl` generated from every project with `valkey_db` (passwords from `secrets/projects/<slug>.env` as SHA-256 hashes; the admin from `secrets/valkey.env`). `docker compose up -d`, a restart only if `valkey.conf` changed, waits for healthy, then `ACL LOAD` | a project added or removed Valkey; rotated Valkey passwords; the Valkey config or image changed | none for users (`ACL LOAD`). A changed `valkey.conf`, compose or image restarts it: seconds, the queues are kept (AOF) |
| `cron` | `/opt/pg/backup.env` (from `secrets/backup.env`, if present), `/etc/cron.daily/pg-backup` (nightly dump to R2), `/etc/cron.weekly/pg-restore-check` (restores the latest dump into a scratch database) | backup settings changed | none |

**Today (2026-11-28)** `edge`, `keys`, `postgres` and `databases` are live (step 5 of the
move, [platform.md § 8](platform.md#8-moving-dnd-sheet-here)). `cron` waits for step 6: it
needs `secrets/backup.env` (the R2 token and the ping URL), and without it the nightly
backup has nowhere to upload. So until then press single steps, not `all`.

## Terraform plan

`terraform-plan.yml`. No inputs. Runs `python scripts/terraform.py plan` and writes to the
run's **summary**: "No changes", or the resources that would change, or the error. The
full plan stays in the runner, because this repository and its logs are public (the plan
shows IPs and Cloudflare ids). Nothing is changed and the state isn't written.

There is no apply button: the state lives in git (`secrets/terraform`, git-crypt), and an
apply has to commit it back through a PR. Apply on the owner's machine:

```powershell
python scripts\terraform.py plan     # the same plan, in full
python scripts\terraform.py apply    # asks for "yes"
git switch -c terraform-state; git add secrets/terraform; git commit -m "Terraform state after ..."
```

## Deploy (in each project)

The project's `deploy.yml`. No inputs. It also runs by itself after every green CI on
`main`; the button is the same deploy by hand (CI was skipped, a secret changed, a retry).
It calls `deploy-app.yml@v1` from here:

1. checks out the project at `main`, unlocks its git-crypt secrets (and the corpus), builds
   the image (`runtime` target);
2. `deploy_app.py`: checks the platform (`edge`; `pg` and the database if the project
   migrates); sets the running release aside (`<name>:previous`, `/opt/<slug>/previous/`);
   uploads the image if it's new; writes `compose.yml` and the env files; runs migrations;
   `docker compose -p <slug> up -d`; writes and validates the site file and reloads Caddy;
   waits for the container's health and the public health URL;
3. if a step fails, it rolls back to the release that ran before and the run fails
   ([deploys.md, What a failure does](deploys.md#what-a-failure-does)).

Downtime: the few seconds the container is recreated. None if only the site file changed.

## Rollback (in each project)

The project's `rollback.yml`. No inputs. `deploy-app.yml@v1` with `action: rollback` builds
and uploads nothing: `deploy_app.py --rollback` swaps the running release with the previous
one (image, compose, env files, site file), restarts the container and waits for health.
The release it replaced becomes the new "previous", so **pressing it again goes forward**.
Migrations and data aren't undone. If the previous release doesn't get healthy, the run
fails and says how to put the running one back (it's kept in `/opt/<slug>/current/`).
Downtime: seconds. Use it when a release deployed fine but turns out wrong; a release that
fails its health check has already been rolled back by the deploy itself.

## Who can press them

Three layers, from GitHub's own to ours:

1. **GitHub.** Only people with write access to a repository can run its workflows by hand.
   Both repositories are personal: the owner is the only admin, and nobody else has write
   unless the owner adds a collaborator.
2. **The workflows.** The first step of every button (and of `deploy-app.yml`, which every
   project's deploy runs) is **Only the owner**: it stops the run unless
   `github.triggering_actor` (whoever started or re-ran it) is the repository's owner. So a
   collaborator with write access still can't deploy, roll back or plan. Automatic deploys
   pass too: they are started by the owner's merge.
3. **Environments** (Settings → Environments, set by the owner in GitHub): `production`
   (the project deploys and rollbacks) and `platform` (the platform deploy). There:
   - **Deployment branches and tags → Selected branches → `main`**: a run from any other
     branch is refused before it gets the secrets;
   - **Required reviewers → the owner** (optional): every run waits for a click on
     "Approve and deploy". The automatic deploy after a merge then waits too.

The secrets (`GIT_CRYPT_KEY`) are never given to runs from forks, and the `v*` tags that
`@v1` points at can be moved only by the owner (`.github/rulesets/release-tags.json`).

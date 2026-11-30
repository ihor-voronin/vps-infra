#!/usr/bin/env python3
"""Deploy the shared part of the VPS: PostgreSQL, project databases, Valkey, Caddy, keys, backups.

Terraform (bootstrap, DNS) runs separately: scripts/terraform.py. This script is stateless,
like the app deploy: every run brings the server to what's in this repository.

    python scripts/deploy_platform.py --dry-run          # print every step, touch nothing
    python scripts/deploy_platform.py                    # all steps
    python scripts/deploy_platform.py --steps databases  # only some: postgres,databases,valkey,edge,keys,cron

Steps, in order (docs/platform.md § 5):
1. postgres   /opt/pg: compose, configs, .env; `docker compose up -d`; wait for healthy
2. databases  every project with `database = true`: create-project.sql with its passwords
3. valkey     /opt/kv: compose, valkey.conf, users.acl (a user + database per project with
              `valkey_db`); `up -d`; restart if valkey.conf changed; wait for healthy; ACL LOAD
4. edge       /opt/edge: compose, Caddyfile, .env; `up -d`; caddy validate + reload
5. keys       the managed block of /root/.ssh/authorized_keys: one deploy key per project
6. cron       nightly backup, weekly restore check
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from vpslib import PASSWORD, SLUG, DeployError, Server, is_encrypted, lf, log, read_env, read_tfvars, wait_for

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / "secrets"
STEPS = ("postgres", "databases", "valkey", "edge", "keys", "cron")
#: Valkey databases a project may get; 0 is nobody's (valkey/valkey.conf: `databases 32`).
VALKEY_DBS = range(1, 32)
#: The highest CONNECTION LIMIT an owner role may get (postgresql.conf: max_connections = 40).
OWNER_LIMIT_MAX = 20
BEGIN = "# >>> vps-infra: project deploy keys (managed, do not edit by hand)"
END = "# <<< vps-infra: project deploy keys"


@dataclass(frozen=True, slots=True)
class Project:
    slug: str
    domain: str
    database: bool
    deploy_key: str
    default: bool = False
    #: Its own Valkey database (and a Valkey user named after the slug); None: no Valkey.
    valkey_db: int | None = None
    #: <slug>_app is also a member of pg_monitor (statistics of every database, no data).
    pg_monitor: bool = False
    #: The brand's page folder (edge/status-pages/<brand>); default: the slug.
    brand: str = ""
    #: CONNECTION LIMIT of the owner role <slug>: more only for apps that run as the owner.
    owner_connection_limit: int = 5


def load_projects(folder: Path) -> list[Project]:
    """projects/*.toml, checked: a valid slug that matches the file name, a domain, one default."""
    projects: list[Project] = []
    for file in sorted(folder.glob("*.toml")):
        data = tomllib.loads(file.read_text(encoding="utf-8"))
        slug = str(data.get("slug", ""))
        if not SLUG.match(slug) or slug != file.stem:
            raise DeployError(f"{file.name}: slug must be lowercase [a-z0-9_] and equal the file name")
        domain = str(data.get("domain", "")).strip()
        if not domain or "/" in domain:
            raise DeployError(f"{file.name}: domain is required (a bare host name)")
        key = str(data.get("deploy_key", "")).strip()
        if key and not key.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-")):
            raise DeployError(f"{file.name}: deploy_key must be an OpenSSH public key")
        owner_limit = data.get("owner_connection_limit", 5)
        if type(owner_limit) is not int or not 1 <= owner_limit <= OWNER_LIMIT_MAX:
            raise DeployError(
                f"{file.name}: owner_connection_limit must be a whole number from 1 to {OWNER_LIMIT_MAX}"
            )
        valkey_db = data.get("valkey_db")
        if valkey_db is not None and (type(valkey_db) is not int or valkey_db not in VALKEY_DBS):
            raise DeployError(f"{file.name}: valkey_db must be a whole number from 1 to {VALKEY_DBS[-1]}")
        projects.append(
            Project(
                slug,
                domain,
                bool(data.get("database", False)),
                key,
                bool(data.get("default", False)),
                valkey_db,
                bool(data.get("pg_monitor", False)),
                str(data.get("brand", "")),
                owner_limit,
            )
        )
    if sum(project.default for project in projects) > 1:
        raise DeployError("only one project may have `default = true`")
    taken = [project.valkey_db for project in projects if project.valkey_db is not None]
    if len(taken) != len(set(taken)):
        raise DeployError("two projects have the same valkey_db: each needs its own")
    return projects


def psql_script(
    slug: str, passwords: dict[str, str], sql: str, *, pg_monitor: bool = False, owner_limit: int = 5
) -> str:
    """create-project.sql with its variables set in the script itself: nothing on the command line."""
    owner, app = passwords.get("OWNER_PASSWORD", ""), passwords.get("APP_PASSWORD", "")
    if not (PASSWORD.match(owner) and PASSWORD.match(app)):
        raise DeployError(f"secrets/projects/{slug}.env: OWNER_PASSWORD and APP_PASSWORD missing or malformed")
    header = f"\\set project {slug}\n\\set owner_password '{owner}'\n\\set app_password '{app}'\n"
    header += f"\\set pg_monitor {'on' if pg_monitor else 'off'}\n\\set owner_conn_limit {int(owner_limit)}\n"
    return header + sql


def valkey_acl(admin_password: str, users: list[tuple[str, int, str]]) -> str:
    """users.acl for /opt/kv: `default` off, an admin, one user per project (slug, db, password).

    A project's user sees only its own database and its own `<slug>:*` pub/sub channels, and
    has every command except @dangerous (FLUSHALL, KEYS, CONFIG, ACL, DEBUG, SHUTDOWN, …).
    Passwords go in as SHA-256 hashes: nothing on the server's disk can be replayed.
    """
    for name, secret in (("admin", admin_password), *((slug, secret) for slug, _, secret in users)):
        if not PASSWORD.match(secret):
            raise DeployError(f"the Valkey password of {name} is missing or malformed")

    def digest(secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()

    # No comment lines: Valkey refuses an ACL file with anything but `user` lines.
    lines = [
        "user default off resetpass -@all",
        f"user admin on #{digest(admin_password)} alldbs ~* &* +@all",
    ]
    lines += [
        f"user {slug} on #{digest(secret)} resetdbs db={db} ~* resetchannels &{slug}:* +@all -@dangerous"
        for slug, db, secret in sorted(users)
    ]
    return "\n".join(lines) + "\n"


def merge_authorized_keys(current: str, keys: dict[str, str]) -> str:
    """Replace only the managed block; every other line (the platform key!) stays as it is."""
    lines = current.splitlines()
    if BEGIN in lines and END in lines:
        start, end = lines.index(BEGIN), lines.index(END)
        lines = lines[:start] + lines[end + 1 :]
    block = [BEGIN] + [f"{key} {slug}-deploy" if len(key.split()) < 3 else key for slug, key in sorted(keys.items())]
    return "\n".join([*lines, *block, END]) + "\n"


def status_pages(project: Project, pages: Path) -> Path:
    """The brand folder for a project's status pages: `brand`, else its slug, else voronin."""
    for name in (project.brand, project.slug):
        if name and (pages / name).is_dir():
            return pages / name
    if project.brand:
        raise DeployError(f"projects/{project.slug}.toml: brand {project.brand!r} has no edge/status-pages/ folder")
    return pages / "voronin"


def default_site(projects: list[Project]) -> str:
    chosen = [project for project in projects if project.default] or projects
    return chosen[0].domain if chosen else "localhost"


class Platform:
    def __init__(self, server: Server, projects: list[Project], root: Path = ROOT) -> None:
        self.server = server
        self.projects = projects
        self.root = root
        self.secrets = root / "secrets"

    def _file(self, relative: str) -> str:
        return (self.root / relative).read_text(encoding="utf-8")

    def _secret(self, relative: str, placeholder: dict[str, str]) -> dict[str, str]:
        """A secrets file; in a dry run a missing or still encrypted one is replaced by a
        placeholder (and said so), so CI can dry-run without the git-crypt key."""
        path = self.secrets / relative
        if self.server.dry_run and (not path.is_file() or is_encrypted(path)):
            state = "encrypted" if path.is_file() else "not here"
            log(f"would read secrets/{relative} ({state}: placeholder used)")
            return placeholder
        return read_tfvars(path) if relative.endswith(".tfvars") else read_env(path)

    def _changed(self, remote: str, text: str) -> bool:
        """The server's copy of a config differs from this one (False when there's none yet)."""
        theirs = self.server.run(f"sha256sum {remote} 2>/dev/null | cut -d' ' -f1", check=False)
        return bool(theirs) and theirs != hashlib.sha256(lf(text).encode()).hexdigest()

    def postgres(self) -> None:
        log("postgres: /opt/pg")
        conf_changed = self._changed("/opt/pg/postgresql.conf", self._file("postgres/postgresql.conf"))
        hba_changed = self._changed("/opt/pg/pg_hba.conf", self._file("postgres/pg_hba.conf"))
        for name in ("compose.yml", "postgresql.conf", "pg_hba.conf", "create-project.sql"):
            self.server.write(f"/opt/pg/{name}", self._file(f"postgres/{name}"))
        self.server.write("/opt/pg/backup.sh", self._file("postgres/backup.sh"), mode="700")
        superuser = self._secret("postgres.env", {"POSTGRES_PASSWORD": "placeholder"})
        if not superuser.get("POSTGRES_PASSWORD"):
            raise DeployError("secrets/postgres.env has no POSTGRES_PASSWORD")
        self.server.write("/opt/pg/.env", f"POSTGRES_PASSWORD={superuser['POSTGRES_PASSWORD']}\n", mode="600")
        self.server.run("cd /opt/pg && docker compose up -d")
        if conf_changed:
            # Some settings (max_connections, max_locks_per_transaction, shared_buffers) take a restart:
            # every project loses its connections for a few seconds.
            log("postgres: postgresql.conf changed, restarting")
            self.server.run("cd /opt/pg && docker compose restart postgres")
        elif hba_changed:
            log("postgres: pg_hba.conf changed, reloading")
            self.server.run("docker exec pg psql -U postgres -Atqc 'SELECT pg_reload_conf()'")
        healthy = wait_for(
            lambda: (
                self.server.dry_run
                or self.server.run("docker inspect -f '{{.State.Health.Status}}' pg", check=False) == "healthy"
            ),
            attempts=30,
            delay=2,
        )
        if not healthy:
            raise DeployError("postgres did not become healthy: docker logs pg")

    def databases(self) -> None:
        sql = self._file("postgres/create-project.sql")
        for project in self.projects:
            if not project.database:
                continue
            log(f"databases: {project.slug}")
            dummy = "x" * 32
            passwords = self._secret(f"projects/{project.slug}.env", {"OWNER_PASSWORD": dummy, "APP_PASSWORD": dummy})
            script = psql_script(
                project.slug, passwords, sql, pg_monitor=project.pg_monitor, owner_limit=project.owner_connection_limit
            )
            self.server.run("docker exec -i pg psql -U postgres -v ON_ERROR_STOP=1 -q -f -", stdin=script.encode())

    def valkey(self) -> None:
        log("valkey: /opt/kv")
        admin = self._secret("valkey.env", {"VALKEY_ADMIN_PASSWORD": "x" * 32}).get("VALKEY_ADMIN_PASSWORD", "")
        users = []
        for project in self.projects:
            if project.valkey_db is None:
                continue
            secret = self._secret(f"projects/{project.slug}.env", {"VALKEY_PASSWORD": "x" * 32})
            users.append((project.slug, project.valkey_db, secret.get("VALKEY_PASSWORD", "")))
        acl = valkey_acl(admin, users)
        config = self._file("valkey/valkey.conf")
        local = hashlib.sha256(lf(config).encode()).hexdigest()
        remote = self.server.run("sha256sum /opt/kv/valkey.conf 2>/dev/null | cut -d' ' -f1", check=False)
        self.server.run("mkdir -p /opt/kv/data")
        self.server.write("/opt/kv/compose.yml", self._file("valkey/compose.yml"))
        self.server.write("/opt/kv/valkey.conf", config)
        self.server.write("/opt/kv/users.acl", acl)
        self.server.run("cd /opt/kv && docker compose up -d")
        if remote and remote != local:
            log("valkey: valkey.conf changed, restarting (the AOF keeps the data)")
            self.server.run("cd /opt/kv && docker compose restart valkey")
        healthy = wait_for(
            lambda: (
                self.server.dry_run
                or self.server.run("docker inspect -f '{{.State.Health.Status}}' kv", check=False) == "healthy"
            ),
            attempts=30,
            delay=2,
        )
        if not healthy:
            raise DeployError("valkey did not become healthy: docker logs kv")
        # The running server rereads users.acl; the admin password goes over stdin, never argv.
        reply = self.server.run("docker exec -i kv valkey-cli", stdin=f"AUTH admin {admin}\nACL LOAD\n".encode())
        if not self.server.dry_run and reply.split() != ["OK", "OK"]:
            raise DeployError(f"valkey: ACL LOAD failed: {reply}")
        log(f"valkey: users {', '.join(slug for slug, _, _ in sorted(users)) or 'none (admin only)'}")

    def edge(self) -> None:
        log("edge: /opt/edge")
        self.server.run("mkdir -p /opt/edge/sites")
        self.server.write("/opt/edge/compose.yml", self._file("edge/compose.yml"))
        self.server.write("/opt/edge/Caddyfile", self._file("edge/Caddyfile"))
        host = self._secret("terraform/terraform.tfvars", {"server_ip": "203.0.113.10"}).get("server_ip", "")
        self.server.write("/opt/edge/.env", f"SERVER_IP={host}\nDEFAULT_SITE={default_site(self.projects)}\n")
        # Status pages per project; the .deploying flags in the same folders stay as they are.
        pages = self.root / "edge" / "status-pages"
        for project in self.projects:
            source = status_pages(project, pages)
            self.server.run(f"mkdir -p /opt/edge/status/{project.slug}")
            for page in sorted(source.glob("*.html")):
                self.server.write(f"/opt/edge/status/{project.slug}/{page.name}", page.read_text(encoding="utf-8"))
            log(f"edge: status pages of {project.slug} from {source.name}")
        self.server.run(
            "cd /opt/edge && docker compose up -d"
            " && docker exec edge-caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"
            " && docker exec edge-caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile"
        )

    def keys(self) -> None:
        keys = {project.slug: project.deploy_key for project in self.projects if project.deploy_key}
        log(f"keys: {', '.join(sorted(keys)) or 'none'}")
        current = self.server.run("cat /root/.ssh/authorized_keys")
        if not self.server.dry_run and not current.strip():
            raise DeployError("authorized_keys is empty: refusing to write it (the platform key must be there)")
        self.server.write("/root/.ssh/authorized_keys", merge_authorized_keys(current, keys), mode="600")

    def cron(self) -> None:
        log("cron: nightly backup, weekly restore check")
        backup = self.secrets / "backup.env"
        if backup.is_file():
            self.server.write("/opt/pg/backup.env", backup.read_text(encoding="utf-8"), mode="600")
        self.server.write("/etc/cron.daily/pg-backup", "#!/bin/sh\nexec /opt/pg/backup.sh backup\n", mode="755")
        self.server.write("/etc/cron.weekly/pg-restore-check", "#!/bin/sh\nexec /opt/pg/backup.sh check\n", mode="755")

    def deploy(self, steps: tuple[str, ...] = STEPS) -> None:
        for step in STEPS:
            if step in steps:
                getattr(self, step)()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the steps, change nothing")
    parser.add_argument("--steps", default=",".join(STEPS), help=f"comma-separated subset of: {','.join(STEPS)}")
    args = parser.parse_args(argv)
    steps = tuple(step.strip() for step in args.steps.split(",") if step.strip())
    try:
        unknown = set(steps) - set(STEPS)
        if unknown:
            raise DeployError(f"unknown steps: {', '.join(sorted(unknown))}")
        projects = load_projects(ROOT / "projects")
        if args.dry_run:
            server = Server("server", "root", "22", Path("key"), dry_run=True)
        else:
            tfvars = read_tfvars(SECRETS / "terraform" / "terraform.tfvars")
            key = SECRETS / "ssh" / "id_ed25519"
            server = Server(tfvars["server_ip"], tfvars.get("ssh_user", "root"), tfvars.get("ssh_port", "22"), key)
        Platform(server, projects).deploy(steps)
    except DeployError as error:
        sys.stderr.write(f"[deploy] error: {error}\n")
        return 1
    log("platform: done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

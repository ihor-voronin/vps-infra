#!/usr/bin/env python3
"""Deploy the shared part of the VPS: PostgreSQL, project databases, Caddy, keys, backups.

Terraform (bootstrap, DNS) runs separately: scripts/terraform.py. This script is stateless,
like the app deploy: every run brings the server to what's in this repository.

    python scripts/deploy_platform.py --dry-run          # print every step, touch nothing
    python scripts/deploy_platform.py                    # all steps
    python scripts/deploy_platform.py --steps databases  # only some: postgres,databases,edge,keys,cron

Steps, in order (docs/platform.md § 5):
1. postgres   /opt/pg: compose, configs, .env; `docker compose up -d`; wait for healthy
2. databases  every project with `database = true`: create-project.sql with its passwords
3. edge       /opt/edge: compose, Caddyfile, .env; `up -d`; caddy validate + reload
4. keys       the managed block of /root/.ssh/authorized_keys: one deploy key per project
5. cron       nightly backup, weekly restore check
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from vpslib import PASSWORD, SLUG, DeployError, Server, is_encrypted, log, read_env, read_tfvars, wait_for

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / "secrets"
STEPS = ("postgres", "databases", "edge", "keys", "cron")
BEGIN = "# >>> vps-infra: project deploy keys (managed, do not edit by hand)"
END = "# <<< vps-infra: project deploy keys"


@dataclass(frozen=True, slots=True)
class Project:
    slug: str
    domain: str
    database: bool
    deploy_key: str
    default: bool = False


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
        projects.append(
            Project(slug, domain, bool(data.get("database", False)), key, bool(data.get("default", False)))
        )
    if sum(project.default for project in projects) > 1:
        raise DeployError("only one project may have `default = true`")
    return projects


def psql_script(slug: str, passwords: dict[str, str], sql: str) -> str:
    """create-project.sql with its variables set in the script itself: nothing on the command line."""
    owner, app = passwords.get("OWNER_PASSWORD", ""), passwords.get("APP_PASSWORD", "")
    if not (PASSWORD.match(owner) and PASSWORD.match(app)):
        raise DeployError(f"secrets/projects/{slug}.env: OWNER_PASSWORD and APP_PASSWORD missing or malformed")
    header = f"\\set project {slug}\n\\set owner_password '{owner}'\n\\set app_password '{app}'\n"
    return header + sql


def merge_authorized_keys(current: str, keys: dict[str, str]) -> str:
    """Replace only the managed block; every other line (the platform key!) stays as it is."""
    lines = current.splitlines()
    if BEGIN in lines and END in lines:
        start, end = lines.index(BEGIN), lines.index(END)
        lines = lines[:start] + lines[end + 1 :]
    block = [BEGIN] + [f"{key} {slug}-deploy" if len(key.split()) < 3 else key for slug, key in sorted(keys.items())]
    return "\n".join([*lines, *block, END]) + "\n"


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

    def postgres(self) -> None:
        log("postgres: /opt/pg")
        for name in ("compose.yml", "postgresql.conf", "pg_hba.conf", "create-project.sql"):
            self.server.write(f"/opt/pg/{name}", self._file(f"postgres/{name}"))
        self.server.write("/opt/pg/backup.sh", self._file("postgres/backup.sh"), mode="700")
        superuser = self._secret("postgres.env", {"POSTGRES_PASSWORD": "placeholder"})
        if not superuser.get("POSTGRES_PASSWORD"):
            raise DeployError("secrets/postgres.env has no POSTGRES_PASSWORD")
        self.server.write("/opt/pg/.env", f"POSTGRES_PASSWORD={superuser['POSTGRES_PASSWORD']}\n", mode="600")
        self.server.run("cd /opt/pg && docker compose up -d")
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
            script = psql_script(project.slug, passwords, sql)
            self.server.run("docker exec -i pg psql -U postgres -v ON_ERROR_STOP=1 -q -f -", stdin=script.encode())

    def edge(self) -> None:
        log("edge: /opt/edge")
        self.server.run("mkdir -p /opt/edge/sites")
        self.server.write("/opt/edge/compose.yml", self._file("edge/compose.yml"))
        self.server.write("/opt/edge/Caddyfile", self._file("edge/Caddyfile"))
        host = self._secret("terraform/terraform.tfvars", {"server_ip": "203.0.113.10"}).get("server_ip", "")
        self.server.write("/opt/edge/.env", f"SERVER_IP={host}\nDEFAULT_SITE={default_site(self.projects)}\n")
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

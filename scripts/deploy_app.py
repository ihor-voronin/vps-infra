#!/usr/bin/env python3
"""Deploy one project to the shared VPS. Every project runs this same script, at a tag.

Run from the project's repository root, with the image already built:

    python <vps-infra>/scripts/deploy_app.py --project deploy/project.toml
    python <vps-infra>/scripts/deploy_app.py --project deploy/project.toml --dry-run

GitHub Actions runs it through .github/workflows/deploy-app.yml. Steps (docs/platform.md § 5):
1. the platform is there: the network `edge`; `pg` and the project's database if it migrates;
   what runs now is kept in /opt/<slug>/previous/ (files, site) and as the `:previous` image;
2. the image: uploaded only when its id changed (/opt/<slug>/IMAGE_ID);
3. /opt/<slug>: compose.yml and the env files from [files] (mode 600);
4. migrations: a one-shot container on `pg` with the owner role; the env file is deleted after;
5. `docker compose -p <slug> up -d --remove-orphans`;
6. the Caddy site file: written, validated, reloaded, or put back as it was;
7. wait for the container's health and the public health URL.

If any of steps 2–7 fails, the deploy rolls back: the previous image, files and site go
back, `up -d` again, and the error says whether the old version is healthy. Migrations
aren't undone (they're forward-only and must keep the previous release working).
"""

from __future__ import annotations

import argparse
import gzip
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from vpslib import SLUG, DeployError, Server, ensure_plaintext, https_ok, log, wait_for

CADDY = "docker exec edge-caddy caddy {action} --config /etc/caddy/Caddyfile --adapter caddyfile"


@dataclass(frozen=True, slots=True)
class AppProject:
    slug: str
    image: str
    compose: Path
    site: Path
    container: str
    health_url: str
    server: Path
    ssh_key: Path
    files: dict[str, Path] = field(default_factory=dict)
    migrate: tuple[str, ...] = ()
    migrate_env: Path | None = None

    @property
    def home(self) -> str:
        return f"/opt/{self.slug}"

    @property
    def previous_image(self) -> str:
        """`name:tag` → `name:previous`: what ran before this deploy, for the rollback."""
        name, _, tag = self.image.rpartition(":")
        return f"{name if name and '/' not in tag else self.image}:previous"


def load_project(path: Path, root: Path) -> AppProject:
    """deploy/project.toml of a project; paths are relative to its repository root."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    slug = str(data.get("slug", ""))
    if not SLUG.match(slug):
        raise DeployError(f"{path}: slug must be lowercase [a-z0-9_]")
    missing = [key for key in ("image", "compose", "site", "container", "health_url") if not data.get(key)]
    if missing:
        raise DeployError(f"{path}: missing {', '.join(missing)}")
    migrate = tuple(str(part) for part in data.get("migrate", ()))
    if migrate and not data.get("migrate_env"):
        raise DeployError(f"{path}: `migrate` needs `migrate_env` (the owner role's URL)")
    files = {str(name): root / str(local) for name, local in dict(data.get("files", {})).items()}
    for name in files:
        if "/" in name or name in {"compose.yml", "IMAGE_ID"}:
            raise DeployError(f"{path}: [files] names are plain file names in /opt/{slug}, not {name!r}")
    return AppProject(
        slug=slug,
        image=str(data["image"]),
        compose=root / str(data["compose"]),
        site=root / str(data["site"]),
        container=str(data["container"]),
        health_url=str(data["health_url"]),
        server=root / str(data.get("server", "deploy/secrets/server.toml")),
        ssh_key=root / str(data.get("ssh_key", "deploy/secrets/ssh/id_ed25519")),
        files=files,
        migrate=migrate,
        migrate_env=root / str(data["migrate_env"]) if data.get("migrate_env") else None,
    )


def local_image_id(image: str) -> str:
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], capture_output=True, check=False
    )
    if result.returncode != 0:
        raise DeployError(f"no {image} image here: build it first")
    return result.stdout.decode().strip()


def save_image(image: str, archive: Path) -> None:
    with (
        subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE) as save,
        gzip.open(archive, "wb", 6) as out,
    ):
        assert save.stdout is not None
        shutil.copyfileobj(save.stdout, out, 1024 * 1024)
    if save.returncode != 0:
        raise DeployError("docker save failed")


class AppDeploy:
    def __init__(
        self,
        project: AppProject,
        server: Server,
        *,
        image_id: Callable[[str], str] = local_image_id,
        save: Callable[[str, Path], None] = save_image,
        public_ok: Callable[[str], bool] = https_ok,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.project = project
        self.server = server
        self.image_id = image_id
        self.save = save
        self.public_ok = public_ok
        self.sleep = sleep
        self.has_previous = False

    # 1 -------------------------------------------------------------------------------
    def check_platform(self) -> None:
        if self.server.dry_run:
            log("would check: the network edge (and pg with the project's database, if it migrates)")
            return
        networks = "edge pg" if self.project.migrate else "edge"
        if self.server.run(f"docker network inspect {networks} >/dev/null 2>&1 && echo ok", check=False) != "ok":
            raise DeployError(f"network(s) {networks} missing: run the vps-infra platform deploy first")
        if self.project.migrate:
            query = f"SELECT 1 FROM pg_database WHERE datname = '{self.project.slug}'"
            if self.server.run(f'docker exec pg psql -U postgres -Atc "{query}"', check=False) != "1":
                raise DeployError(
                    f"no database {self.project.slug!r}: add projects/{self.project.slug}.toml and its secrets "
                    "in vps-infra, then run the platform deploy"
                )

    def _kept_names(self) -> str:
        """The files of /opt/<slug> a rollback puts back (dotfiles like .env included)."""
        return " ".join(shlex.quote(name) for name in ("compose.yml", "IMAGE_ID", *self.project.files))

    def keep_previous(self) -> None:
        """What runs now, set aside for the rollback: the image as `:previous`, the files, the site."""
        home, previous = self.project.home, f"{self.project.home}/previous"
        names = self._kept_names()
        image, keep = shlex.quote(self.project.image), shlex.quote(self.project.previous_image)
        site = f"/opt/edge/sites/{self.project.slug}.caddy"
        answer = self.server.run(
            f"rm -rf {previous} && mkdir -p {previous}"
            f" && for f in {names}; do if [ -f {home}/$f ]; then cp -p {home}/$f {previous}/; fi; done"
            f" && if [ -f {site} ]; then cp -p {site} {previous}/site.caddy; fi"
            f" && if docker image inspect {image} >/dev/null 2>&1; then docker tag {image} {keep} && echo kept; fi"
        )
        self.has_previous = answer.endswith("kept")

    # 2 -------------------------------------------------------------------------------
    def ship_image(self) -> None:
        image_id = self.image_id(self.project.image)
        if self.server.run(f"cat {self.project.home}/IMAGE_ID 2>/dev/null || true") == image_id:
            log("the server already has this image: not uploading")
            return
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "image.tar.gz"
            log("docker save + gzip…")
            self.save(self.project.image, archive)
            remote = f"/tmp/{self.project.slug}-image.tar.gz"
            self.server.put(archive, remote)
        self.server.run(f"docker load -i {remote} && rm -f {remote}")
        self.server.write(f"{self.project.home}/IMAGE_ID", image_id)

    # 3 -------------------------------------------------------------------------------
    def write_files(self) -> None:
        self.server.run(f"mkdir -p {self.project.home}")
        self.server.write(f"{self.project.home}/compose.yml", self.project.compose.read_text(encoding="utf-8"))
        for name, local in self.project.files.items():
            ensure_plaintext(local)
            self.server.write(f"{self.project.home}/{name}", local.read_text(encoding="utf-8"), mode="600")

    # 4 -------------------------------------------------------------------------------
    def migrate(self) -> None:
        if not self.project.migrate or self.project.migrate_env is None:
            return
        ensure_plaintext(self.project.migrate_env)
        env = f"/tmp/{self.project.slug}-migrate.env"
        self.server.write(env, self.project.migrate_env.read_text(encoding="utf-8"), mode="600")
        command = shlex.join(self.project.migrate)
        log(f"migrations: {command}")
        try:
            self.server.run(
                f"docker run --rm --network pg --env-file {env} {shlex.quote(self.project.image)} {command}"
            )
        finally:
            self.server.run(f"rm -f {env}", check=False)

    # 5 -------------------------------------------------------------------------------
    def up(self) -> None:
        self.server.run(
            f"cd {self.project.home} && DEPLOY_IMAGE={shlex.quote(self.project.image)}"
            f" docker compose -p {self.project.slug} -f compose.yml up -d --remove-orphans"
            " && docker image prune -f >/dev/null"
        )

    # 6 -------------------------------------------------------------------------------
    def site(self) -> None:
        site = f"/opt/edge/sites/{self.project.slug}.caddy"
        self.server.run(f"if [ -f {site} ]; then cp {site} {site}.bak; else rm -f {site}.bak; fi")
        self.server.write(site, self.project.site.read_text(encoding="utf-8"))
        try:
            self.server.run(CADDY.format(action="validate"))
        except DeployError:
            # Put the previous site file back (or none): every other site keeps working.
            self.server.run(f"if [ -f {site}.bak ]; then mv {site}.bak {site}; else rm -f {site}; fi", check=False)
            raise
        self.server.run(CADDY.format(action="reload") + f" && rm -f {site}.bak")

    # 7 -------------------------------------------------------------------------------
    def wait(self) -> None:
        if self.server.dry_run:
            log(f"would wait for {self.project.container} and {self.project.health_url}")
            return
        if not self._healthy(attempts=45):
            logs = self.server.run(f"docker logs --tail 60 {self.project.container}", check=False)
            raise DeployError(f"{self.project.container} did not become healthy\n{logs}")
        if not wait_for(lambda: self.public_ok(self.project.health_url), attempts=30, delay=3, sleep=self.sleep):
            log(f"warning: {self.project.health_url} isn't answering yet (a new certificate?)")

    def _healthy(self, attempts: int) -> bool:
        status = f"docker inspect -f '{{{{.State.Health.Status}}}}' {self.project.container} 2>/dev/null || true"
        return wait_for(lambda: self.server.run(status) == "healthy", attempts=attempts, delay=2, sleep=self.sleep)

    # rollback ------------------------------------------------------------------------
    def roll_back(self, error: DeployError) -> DeployError:
        """Put back what keep_previous set aside and start it; the error says how that went."""
        if not self.has_previous:
            return DeployError(f"{error}\nno previous version on the server to go back to (the first deploy)")
        log("the deploy failed: rolling back to the previous version…")
        home, previous = self.project.home, f"{self.project.home}/previous"
        site = f"/opt/edge/sites/{self.project.slug}.caddy"
        image, keep = shlex.quote(self.project.image), shlex.quote(self.project.previous_image)
        names = self._kept_names()
        steps = [
            f"for f in {names}; do if [ -f {previous}/$f ]; then cp -p {previous}/$f {home}/; fi; done",
            f"docker tag {keep} {image}",
            f"if [ -f {previous}/site.caddy ]; then cp -p {previous}/site.caddy {site}; else rm -f {site}; fi",
            CADDY.format(action="reload"),
            f"cd {home} && DEPLOY_IMAGE={image}"
            f" docker compose -p {self.project.slug} -f compose.yml up -d --remove-orphans",
        ]
        for command in steps:
            try:
                self.server.run(command)
            except DeployError as failure:
                return DeployError(f"{error}\nthe rollback failed too, at: {command}\n{failure}")
        if not self._healthy(attempts=30):
            logs = self.server.run(f"docker logs --tail 60 {self.project.container}", check=False)
            return DeployError(f"{error}\nrolled back, but the previous version isn't healthy either\n{logs}")
        return DeployError(f"{error}\nrolled back: the previous version is running and healthy")

    def deploy(self) -> None:
        self.check_platform()
        self.keep_previous()
        for step in (self.ship_image, self.write_files, self.migrate, self.up, self.site, self.wait):
            try:
                step()
            except DeployError as error:
                raise self.roll_back(error) from error
        log(f"done: {self.project.health_url}")


def connect(project: AppProject, *, dry_run: bool) -> Server:
    if dry_run:
        return Server("server", "root", "22", project.ssh_key, dry_run=True)
    ensure_plaintext(project.server)
    ensure_plaintext(project.ssh_key)
    data = tomllib.loads(project.server.read_text(encoding="utf-8"))
    if sys.platform != "win32":
        project.ssh_key.chmod(0o600)  # ssh refuses a key with wider permissions
    return Server(str(data["host"]), str(data.get("user", "root")), str(data.get("port", 22)), project.ssh_key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, default=Path("deploy/project.toml"))
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="the project's repository root")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        project = load_project(args.root / args.project, args.root)
        server = connect(project, dry_run=args.dry_run)
        if args.dry_run:
            deploy = AppDeploy(
                project, server, image_id=lambda image: "sha256:dry-run", save=lambda image, archive: None
            )
        else:
            deploy = AppDeploy(project, server)
        deploy.deploy()
    except DeployError as error:
        sys.stderr.write(f"[deploy] error: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

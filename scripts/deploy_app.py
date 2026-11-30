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
5. `docker compose -p <slug> up -d --remove-orphans`; from here until the end (healthy or
   rolled back) /opt/edge/status/<slug>/.deploying is set, so the edge shows «updating»;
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
#: One project's `docker image prune` must not run while another's `docker load` is ingesting
#: blobs (containerd then fails with "lease does not exist"): both take this lock on the server.
IMAGES_LOCK = "flock -w 300 /run/vps-infra-images.lock"
#: A `docker load` that still fails is tried again after a pause (a transient containerd error).
LOAD_ATTEMPTS = 3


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
    # One or more env files, concatenated in this order into the migrate container's env file.
    migrate_env: tuple[Path, ...] = ()
    # Mount /opt/<slug>/state (mode 700) at /state in the migrate container, as root: for what
    # the migration writes once and the app reads later (voronin.app.id: ZITADEL's first PATs).
    migrate_state: bool = False

    @property
    def home(self) -> str:
        return f"/opt/{self.slug}"

    @property
    def previous_image(self) -> str:
        """`name:tag` → `name:previous`: what ran before this deploy, for the rollback."""
        return self.tagged("previous")

    def tagged(self, tag: str) -> str:
        """The project's image under another tag (`name:local` → `name:<tag>`)."""
        name, _, current = self.image.rpartition(":")
        return f"{name if name and '/' not in current else self.image}:{tag}"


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
    raw_env = data.get("migrate_env") or ()
    migrate_env = tuple(root / str(item) for item in ([raw_env] if isinstance(raw_env, str) else raw_env))
    if migrate and not migrate_env:
        raise DeployError(f"{path}: `migrate` needs `migrate_env` (the owner role's URL)")
    migrate_state = data.get("migrate_state", False)
    if not isinstance(migrate_state, bool):
        raise DeployError(f"{path}: `migrate_state` is true or false")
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
        migrate_env=migrate_env,
        migrate_state=migrate_state,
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
        self.has_previous = self._set_aside(f"{self.project.home}/previous", self.project.previous_image)

    def _set_aside(self, folder: str, tag: str) -> bool:
        """Copy the running release (files, site, image as `tag`) into `folder`; False if no image."""
        home, names = self.project.home, self._kept_names()
        image, keep = shlex.quote(self.project.image), shlex.quote(tag)
        site = f"/opt/edge/sites/{self.project.slug}.caddy"
        answer = self.server.run(
            f"rm -rf {folder} && mkdir -p {folder}"
            f" && for f in {names}; do if [ -f {home}/$f ]; then cp -p {home}/$f {folder}/; fi; done"
            f" && if [ -f {site} ]; then cp -p {site} {folder}/site.caddy; fi"
            f" && if docker image inspect {image} >/dev/null 2>&1; then docker tag {image} {keep} && echo kept; fi"
        )
        return answer.endswith("kept")

    def _restore(self, folder: str, tag: str) -> None:
        """Put a set-aside release back and start it (raises DeployError at the first failing command)."""
        home, names = self.project.home, self._kept_names()
        site = f"/opt/edge/sites/{self.project.slug}.caddy"
        image, keep = shlex.quote(self.project.image), shlex.quote(tag)
        for command in (
            f"for f in {names}; do if [ -f {folder}/$f ]; then cp -p {folder}/$f {home}/; fi; done",
            f"docker tag {keep} {image}",
            f"if [ -f {folder}/site.caddy ]; then cp -p {folder}/site.caddy {site}; else rm -f {site}; fi",
            CADDY.format(action="reload"),
            f"cd {home} && DEPLOY_IMAGE={image}"
            f" docker compose -p {self.project.slug} -f compose.yml up -d --remove-orphans",
        ):
            self.server.run(command)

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
        for attempt in range(1, LOAD_ATTEMPTS + 1):
            try:
                self.server.run(f"{IMAGES_LOCK} docker load -i {remote}")
                break
            except DeployError as error:
                if attempt == LOAD_ATTEMPTS:
                    self.server.run(f"rm -f {remote}", check=False)
                    raise
                log(f"docker load failed (attempt {attempt} of {LOAD_ATTEMPTS}), trying again: {error}")
                self.sleep(10)
        self.server.run(f"rm -f {remote}", check=False)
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
        if not self.project.migrate or not self.project.migrate_env:
            return
        parts = []
        for local in self.project.migrate_env:
            ensure_plaintext(local)
            text = local.read_text(encoding="utf-8")
            parts.append(text if text.endswith("\n") or not text else text + "\n")
        env = f"/tmp/{self.project.slug}-migrate.env"
        self.server.write(env, "".join(parts), mode="600")
        state = ""
        if self.project.migrate_state:
            folder = f"{self.project.home}/state"
            self.server.run(f"mkdir -p {folder} && chmod 700 {folder}")
            state = f" --user 0 -v {folder}:/state"
        command = shlex.join(self.project.migrate)
        log(f"migrations: {command}")
        try:
            self.server.run(
                f"docker run --rm --network pg{state} --env-file {env} {shlex.quote(self.project.image)} {command}"
            )
        finally:
            self.server.run(f"rm -f {env}", check=False)

    # 5 -------------------------------------------------------------------------------
    def up(self) -> None:
        self.server.run(
            f"cd {self.project.home} && DEPLOY_IMAGE={shlex.quote(self.project.image)}"
            f" docker compose -p {self.project.slug} -f compose.yml up -d --remove-orphans"
            f" && {IMAGES_LOCK} docker image prune -f >/dev/null"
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
        try:
            self._restore(f"{self.project.home}/previous", self.project.previous_image)
        except DeployError as failure:
            return DeployError(f"{error}\nthe rollback failed too: {failure}")
        if not self._healthy(attempts=30):
            logs = self.server.run(f"docker logs --tail 60 {self.project.container}", check=False)
            return DeployError(f"{error}\nrolled back, but the previous version isn't healthy either\n{logs}")
        return DeployError(f"{error}\nrolled back: the previous version is running and healthy")

    # the edge's «updating» page ---------------------------------------------------------
    def deploying(self, on: bool) -> None:
        """The flag the edge Caddy reads: its proxy errors show the «updating» page (503).

        Never fails a deploy: without the flag people see the 502 page instead, that's all.
        """
        folder = f"/opt/edge/status/{self.project.slug}"
        command = f"mkdir -p {folder} && touch {folder}/.deploying" if on else f"rm -f {folder}/.deploying"
        self.server.run(command, check=False)

    def deploy(self) -> None:
        self.check_platform()
        self.keep_previous()
        try:
            for step in (self.ship_image, self.write_files, self.migrate, self.up, self.site, self.wait):
                if step == self.up:
                    self.deploying(True)
                try:
                    step()
                except DeployError as error:
                    raise self.roll_back(error) from error
        finally:
            self.deploying(False)
        log(f"done: {self.project.health_url}")

    def rollback(self) -> None:
        """By hand (the Rollback button): swap the running release with the previous one.

        The running release becomes the new `previous`, so a second rollback goes forward again.
        Migrations aren't undone, as in the automatic rollback.
        """
        previous, current = f"{self.project.home}/previous", f"{self.project.home}/current"
        keep, aside = self.project.previous_image, self.project.tagged("current")
        check = (
            f"if [ -f {previous}/compose.yml ] && docker image inspect {shlex.quote(keep)} >/dev/null 2>&1;"
            " then echo yes; fi"
        )
        if not self.server.dry_run and self.server.run(check) != "yes":
            raise DeployError(f"nothing to roll back to: no {previous}/ or {keep} on the server")
        log("rolling back: the previous release starts, the running one becomes the previous")
        self._set_aside(current, aside)
        self.deploying(True)
        try:
            try:
                self._restore(previous, keep)
            except DeployError as failure:
                raise DeployError(
                    f"the rollback failed: {failure}\nthe running release is kept in {current}/"
                ) from failure
            if not self.server.dry_run and not self._healthy(attempts=45):
                logs = self.server.run(f"docker logs --tail 60 {self.project.container}", check=False)
                raise DeployError(
                    f"the previous release isn't healthy: to go forward again, restore {current}/ "
                    f"(docs/deploys.md, rollback by hand)\n{logs}"
                )
        finally:
            self.deploying(False)
        self.server.run(
            f"rm -rf {previous} && mv {current} {previous}"
            f" && docker tag {shlex.quote(aside)} {shlex.quote(keep)} && docker rmi {shlex.quote(aside)} >/dev/null"
        )
        log(f"rolled back: {self.project.health_url} runs the previous release (press again to go forward)")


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
    parser.add_argument(
        "--rollback", action="store_true", help="swap the running release with the previous one (no build, no upload)"
    )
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
        if args.rollback:
            deploy.rollback()
        else:
            deploy.deploy()
    except DeployError as error:
        sys.stderr.write(f"[deploy] error: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

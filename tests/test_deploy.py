"""The deploy scripts against a fake server: the order of steps, what reaches the server, refusals."""

from __future__ import annotations

import dataclasses
import datetime
import re
import shutil
from collections.abc import Iterator
from pathlib import Path

import deploy_app
import deploy_platform
import new_project_secrets
import pytest
from vpslib import MAGIC, DeployError, ensure_plaintext, lf, read_env, read_tfvars

HERE = Path(__file__).resolve().parent
FIXTURE_APP = HERE / "fixtures" / "app"
ROOT = HERE.parent
TMP = HERE / "_tmp"


class FakeServer:
    """Records every command and file; answers from `replies` (first matching substring)."""

    dry_run = False

    def __init__(self, replies: dict[str, str] | None = None, fail: tuple[str, ...] = ()) -> None:
        self.replies = replies or {}
        self.fail = fail
        self.log: list[str] = []
        self.files: dict[str, tuple[str, str]] = {}

    def run(self, command: str, *, stdin: bytes | None = None, check: bool = True) -> str:
        self.log.append(f"run {command}")
        if any(part in command for part in self.fail):
            if check:
                raise DeployError(f"failed: {command}")
            return ""
        if stdin:
            self.files[f"stdin:{len(self.log)}"] = (stdin.decode(), "")
        return next((reply for part, reply in self.replies.items() if part in command), "")

    def put(self, local: Path, remote: str) -> None:
        self.log.append(f"put {remote}")

    def write(self, remote: str, content: str, mode: str = "644") -> None:
        self.log.append(f"write {remote}")
        self.files[remote] = (content, mode)


@pytest.fixture()
def tmp() -> Iterator[Path]:
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir()
    try:
        yield TMP
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


def _platform_ready() -> dict[str, str]:
    return {"docker network inspect": "ok", "pg_database": "1", "Health.Status": "healthy"}


def _app(server: FakeServer, image_id: str = "sha256:new") -> deploy_app.AppDeploy:
    project = deploy_app.load_project(FIXTURE_APP / "deploy" / "project.toml", FIXTURE_APP)
    return deploy_app.AppDeploy(
        project,
        server,
        image_id=lambda image: image_id,
        save=lambda image, archive: None,
        public_ok=lambda url: True,
        sleep=lambda seconds: None,
    )


# --- app deploy ---------------------------------------------------------------------------


def test_app_deploy_runs_the_steps_in_order() -> None:
    server = FakeServer(_platform_ready())
    _app(server).deploy()
    steps = [entry for entry in server.log if not entry.startswith(("run if [", "run rm -f /tmp"))]
    order = [
        "run docker network inspect edge pg",
        "run docker exec pg psql",
        "run rm -rf /opt/example/previous",
        "run cat /opt/example/IMAGE_ID",
        "put /tmp/example-image.tar.gz",
        "run flock -w 300 /run/vps-infra-images.lock docker load",
        "write /opt/example/IMAGE_ID",
        "run mkdir -p /opt/example",
        "write /opt/example/compose.yml",
        "write /opt/example/.env",
        "write /opt/example/database.env",
        "write /tmp/example-migrate.env",
        "run docker run --rm --network pg --env-file /tmp/example-migrate.env example:local python -m example.db migrate",
        "run cd /opt/example && DEPLOY_IMAGE=example:local docker compose -p example",
        "write /opt/edge/sites/example.caddy",
        "run docker exec edge-caddy caddy validate",
        "run docker exec edge-caddy caddy reload",
        "run docker inspect -f",
    ]
    position = 0
    for expected in order:
        while position < len(steps) and not steps[position].startswith(expected):
            position += 1
        assert position < len(steps), f"step missing or out of order: {expected}"
    # Secrets go up with mode 600, and the owner URL never stays on the server.
    assert server.files["/opt/example/.env"][1] == "600"
    assert server.files["/tmp/example-migrate.env"] == ("EXAMPLE_DATABASE_URL=fixture-owner-url\n", "600")
    assert "run rm -f /tmp/example-migrate.env" in server.log


class FlakyLoad(FakeServer):
    """`docker load` fails the first `failures` times, as a racing containerd GC would make it."""

    def __init__(self, failures: int) -> None:
        super().__init__(_platform_ready())
        self.failures = failures

    def run(self, command: str, *, stdin: bytes | None = None, check: bool = True) -> str:
        if "docker load" in command and self.failures:
            self.failures -= 1
            self.log.append(f"run {command}")
            raise DeployError("failed commit on ref: lease does not exist")
        return super().run(command, stdin=stdin, check=check)


def test_docker_load_is_locked_and_retried() -> None:
    server = FlakyLoad(failures=2)
    _app(server).deploy()
    loads = [entry for entry in server.log if "docker load" in entry]
    assert len(loads) == 3 and all("flock -w 300 /run/vps-infra-images.lock docker load" in e for e in loads)
    prune = next(entry for entry in server.log if "image prune" in entry)
    assert "flock -w 300 /run/vps-infra-images.lock docker image prune" in prune
    assert "run rm -f /tmp/example-image.tar.gz" in server.log


def test_docker_load_gives_up_after_three_tries() -> None:
    server = FlakyLoad(failures=5)
    with pytest.raises(DeployError, match="lease does not exist"):
        _app(server).deploy()
    assert len([entry for entry in server.log if "docker load" in entry]) == 3


def test_same_image_is_not_uploaded_again() -> None:
    server = FakeServer({**_platform_ready(), "IMAGE_ID": "sha256:same"})
    _app(server, image_id="sha256:same").deploy()
    assert not any(entry.startswith("put ") for entry in server.log)


def test_missing_platform_stops_before_anything_changes() -> None:
    server = FakeServer({"docker network inspect": ""})
    with pytest.raises(DeployError, match="platform deploy"):
        _app(server).deploy()
    assert not any(entry.startswith(("write", "put")) for entry in server.log)


def test_project_without_migrations_needs_only_edge() -> None:
    server = FakeServer(_platform_ready())
    app = _app(server)
    app.project = dataclasses.replace(app.project, migrate=(), migrate_env=())
    app.deploy()
    assert "run docker network inspect edge >/dev/null 2>&1 && echo ok" in server.log
    assert not any("pg_database" in entry or "--network pg" in entry for entry in server.log)


def test_missing_database_names_the_fix() -> None:
    server = FakeServer({"docker network inspect": "ok", "pg_database": ""})
    with pytest.raises(DeployError, match=r"projects/example\.toml"):
        _app(server).deploy()


def test_migrate_env_files_are_concatenated() -> None:
    server = FakeServer(_platform_ready())
    app = _app(server)
    secrets = FIXTURE_APP / "deploy" / "secrets"
    app.project = dataclasses.replace(app.project, migrate_env=(secrets / "migrate.env", secrets / "prod.env"))
    app.migrate()
    assert server.files["/tmp/example-migrate.env"] == (
        "EXAMPLE_DATABASE_URL=fixture-owner-url\nEXAMPLE_MODE=fixture\n",
        "600",
    )
    assert "run rm -f /tmp/example-migrate.env" in server.log


def test_migrate_state_mounts_a_private_folder() -> None:
    server = FakeServer(_platform_ready())
    app = _app(server)
    app.project = dataclasses.replace(app.project, migrate_state=True)
    app.migrate()
    assert "run mkdir -p /opt/example/state && chmod 700 /opt/example/state" in server.log
    assert (
        "run docker run --rm --network pg --user 0 -v /opt/example/state:/state"
        " --env-file /tmp/example-migrate.env example:local python -m example.db migrate"
    ) in server.log


def test_no_state_folder_by_default() -> None:
    server = FakeServer(_platform_ready())
    _app(server).migrate()
    assert not any("/state" in entry for entry in server.log)


def test_migrate_options_load(tmp: Path) -> None:
    file = tmp / "project.toml"
    base = 'slug = "ok"\nimage = "x"\ncompose = "c"\nsite = "s"\ncontainer = "c"\nhealth_url = "u"\nmigrate = ["m"]\n'
    file.write_text(base + 'migrate_env = "a.env"\n', encoding="utf-8")
    project = deploy_app.load_project(file, tmp)
    assert project.migrate_env == (tmp / "a.env",)
    assert project.migrate_state is False
    file.write_text(base + 'migrate_env = ["a.env", "b.env"]\nmigrate_state = true\n', encoding="utf-8")
    project = deploy_app.load_project(file, tmp)
    assert project.migrate_env == (tmp / "a.env", tmp / "b.env")
    assert project.migrate_state is True
    file.write_text(base + "migrate_env = []\n", encoding="utf-8")
    with pytest.raises(DeployError, match="migrate_env"):
        deploy_app.load_project(file, tmp)
    file.write_text(base + 'migrate_env = "a.env"\nmigrate_state = "yes"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="migrate_state"):
        deploy_app.load_project(file, tmp)


def test_failed_migration_keeps_the_old_app_and_removes_the_env_file() -> None:
    server = FakeServer(_platform_ready(), fail=("docker run --rm --network pg",))
    with pytest.raises(DeployError):
        _app(server).deploy()
    assert "run rm -f /tmp/example-migrate.env" in server.log
    assert not any("compose -p example" in entry for entry in server.log)


def test_invalid_site_file_is_put_back() -> None:
    server = FakeServer(_platform_ready(), fail=("caddy validate",))
    with pytest.raises(DeployError):
        _app(server).deploy()
    assert any("mv /opt/edge/sites/example.caddy.bak" in entry for entry in server.log)
    assert not any("caddy reload" in entry for entry in server.log)


class BrokenRelease(FakeServer):
    """The new release never gets healthy; the previous one does once its image is back."""

    def __init__(self) -> None:
        super().__init__({**_platform_ready(), "docker image inspect": "kept"})
        self.restored = False

    def run(self, command: str, *, stdin: bytes | None = None, check: bool = True) -> str:
        if command.startswith("docker tag example:previous example:local"):
            self.restored = True
        if "Health.Status" in command:
            self.log.append(f"run {command}")
            return "healthy" if self.restored else "unhealthy"
        return super().run(command, stdin=stdin, check=check)


def test_unhealthy_release_rolls_back_to_the_previous_one() -> None:
    server = BrokenRelease()
    with pytest.raises(DeployError, match="rolled back: the previous version is running and healthy"):
        _app(server).deploy()
    keep = next(entry for entry in server.log if entry.startswith("run rm -rf /opt/example/previous"))
    assert "cp -p /opt/edge/sites/example.caddy /opt/example/previous/site.caddy" in keep
    assert "docker tag example:local example:previous" in keep
    restore = server.log[server.log.index("run docker tag example:previous example:local") :]
    assert any("cp -p /opt/example/previous/site.caddy /opt/edge/sites/example.caddy" in entry for entry in restore)
    assert any("caddy reload" in entry for entry in restore)
    assert any("docker compose -p example -f compose.yml up -d" in entry for entry in restore)


def test_rollback_that_stays_unhealthy_says_so() -> None:
    server = FakeServer({**_platform_ready(), "docker image inspect": "kept", "Health.Status": "unhealthy"})
    with pytest.raises(DeployError, match="isn't healthy either"):
        _app(server).deploy()


def test_first_deploy_has_nothing_to_roll_back_to() -> None:
    server = FakeServer({**_platform_ready(), "Health.Status": "unhealthy"})
    with pytest.raises(DeployError, match="no previous version"):
        _app(server).deploy()
    assert "run docker tag example:previous example:local" not in server.log


def test_rollback_button_swaps_the_running_and_previous_releases() -> None:
    server = FakeServer({"then echo yes": "yes", "docker image inspect": "kept", "Health.Status": "healthy"})
    _app(server).rollback()
    log = server.log
    aside = next(i for i, e in enumerate(log) if e.startswith("run rm -rf /opt/example/current"))
    restore = log.index("run docker tag example:previous example:local")
    rotate = next(i for i, e in enumerate(log) if e.startswith("run rm -rf /opt/example/previous && mv"))
    assert aside < restore < rotate
    assert "docker tag example:local example:current" in log[aside]
    assert "docker tag example:current example:previous" in log[rotate]
    assert not any(e.startswith(("put ", "write ")) for e in log), "a rollback uploads nothing"


def test_rollback_button_without_a_previous_release() -> None:
    server = FakeServer({"then echo yes": ""})
    with pytest.raises(DeployError, match="nothing to roll back to"):
        _app(server).rollback()
    assert len(server.log) == 1


def test_rollback_button_to_an_unhealthy_release_keeps_the_current_one() -> None:
    server = FakeServer({"then echo yes": "yes", "docker image inspect": "kept", "Health.Status": "unhealthy"})
    with pytest.raises(DeployError, match="restore /opt/example/current/"):
        _app(server).rollback()
    assert not any(e.startswith("run rm -rf /opt/example/previous && mv") for e in server.log)


FLAG_ON = "run mkdir -p /opt/edge/status/example && touch /opt/edge/status/example/.deploying"
FLAG_OFF = "run rm -f /opt/edge/status/example/.deploying"


def test_deploy_flag_spans_the_restart_until_healthy() -> None:
    server = FakeServer(_platform_ready())
    _app(server).deploy()
    log = server.log
    migrate = next(i for i, e in enumerate(log) if e.startswith("run docker run --rm --network pg"))
    up = next(i for i, e in enumerate(log) if "docker compose -p example -f compose.yml up -d" in e)
    health = max(i for i, e in enumerate(log) if "Health.Status" in e)
    assert migrate < log.index(FLAG_ON) < up < health < log.index(FLAG_OFF)
    assert log.count(FLAG_ON) == 1


@pytest.mark.parametrize(
    "server",
    [
        BrokenRelease,  # rolled back, healthy
        lambda: FakeServer({**_platform_ready(), "docker image inspect": "kept", "Health.Status": "unhealthy"}),
        lambda: FakeServer({**_platform_ready(), "Health.Status": "unhealthy"}),  # first deploy
        lambda: FakeServer(_platform_ready(), fail=("migrate",)),  # fails before the restart
    ],
)
def test_deploy_flag_is_always_cleared(server) -> None:  # noqa: ANN001 - a factory
    fake = server()
    with pytest.raises(DeployError):
        _app(fake).deploy()
    assert fake.log[-1] == FLAG_OFF or fake.log[-1].startswith("run docker logs")
    assert FLAG_OFF in fake.log
    assert fake.log.index(FLAG_OFF) > max((i for i, e in enumerate(fake.log) if e == FLAG_ON), default=-1)


def test_rollback_button_sets_and_clears_the_deploy_flag() -> None:
    for health, fails in (("healthy", False), ("unhealthy", True)):
        server = FakeServer({"then echo yes": "yes", "docker image inspect": "kept", "Health.Status": health})
        if fails:
            with pytest.raises(DeployError):
                _app(server).rollback()
        else:
            _app(server).rollback()
        restore = server.log.index("run docker tag example:previous example:local")
        assert server.log.index(FLAG_ON) < restore < server.log.index(FLAG_OFF)


def test_rollback_dry_run_cli(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--root", str(FIXTURE_APP), "--project", "deploy/project.toml", "--dry-run", "--rollback"]
    assert deploy_app.main(args) == 0
    out = capsys.readouterr().out
    assert "would run: docker tag example:previous example:local" in out
    assert "docker save" not in out


def test_previous_image_tag() -> None:
    project = deploy_app.load_project(FIXTURE_APP / "deploy" / "project.toml", FIXTURE_APP)
    for image, previous in (
        ("example:local", "example:previous"),
        ("example", "example:previous"),
        ("ghcr.io/me/app:1.2", "ghcr.io/me/app:previous"),
        ("registry:5000/app", "registry:5000/app:previous"),
    ):
        assert dataclasses.replace(project, image=image).previous_image == previous


def test_project_file_is_checked(tmp: Path) -> None:
    bad = tmp / "project.toml"
    bad.write_text('slug = "Bad-Slug"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="slug"):
        deploy_app.load_project(bad, tmp)
    bad.write_text('slug = "ok"\nimage = "x"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="missing"):
        deploy_app.load_project(bad, tmp)
    base = 'slug = "ok"\nimage = "x"\ncompose = "c"\nsite = "s"\ncontainer = "c"\nhealth_url = "u"\n'
    bad.write_text(base + 'migrate = ["m"]\n', encoding="utf-8")
    with pytest.raises(DeployError, match="migrate_env"):
        deploy_app.load_project(bad, tmp)
    bad.write_text(base + '[files]\n"../x" = "y"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="plain file names"):
        deploy_app.load_project(bad, tmp)


def test_app_dry_run_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert deploy_app.main(["--root", str(FIXTURE_APP), "--project", "deploy/project.toml", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would run: docker run --rm --network pg" in out
    assert "done: https://example.test/healthz" in out


# --- platform deploy ----------------------------------------------------------------------


def test_real_project_files_load() -> None:
    projects = deploy_platform.load_projects(ROOT / "projects")
    assert "dndsheet" in [project.slug for project in projects]
    assert deploy_platform.default_site(projects) == "dnd.voronin.app"


def test_project_files_are_checked(tmp: Path) -> None:
    (tmp / "ab.toml").write_text('slug = "b"\ndomain = "a.test"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="file name"):
        deploy_platform.load_projects(tmp)
    (tmp / "ab.toml").write_text('slug = "ab"\ndomain = "a.test"\ndeploy_key = "not a key"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="public key"):
        deploy_platform.load_projects(tmp)
    (tmp / "ab.toml").write_text('slug = "ab"\ndomain = ""\n', encoding="utf-8")
    with pytest.raises(DeployError, match="domain"):
        deploy_platform.load_projects(tmp)


def test_authorized_keys_keep_everything_outside_the_block() -> None:
    current = "ssh-ed25519 AAAAplatform root@laptop\n"
    first = deploy_platform.merge_authorized_keys(current, {"dndsheet": "ssh-ed25519 AAAAdnd"})
    assert first.startswith("ssh-ed25519 AAAAplatform root@laptop\n")
    assert "ssh-ed25519 AAAAdnd dndsheet-deploy" in first
    # Rerun with another set: the block is replaced, not appended, and the platform key stays.
    second = deploy_platform.merge_authorized_keys(first, {"other": "ssh-ed25519 AAAAother other@ci"})
    assert "AAAAdnd" not in second
    assert "ssh-ed25519 AAAAother other@ci" in second
    assert second.count(deploy_platform.BEGIN) == 1
    assert "AAAAplatform" in second


def test_psql_script_refuses_odd_passwords() -> None:
    good = {"OWNER_PASSWORD": "a" * 32, "APP_PASSWORD": "b" * 32}
    script = deploy_platform.psql_script("dndsheet", good, "SELECT 1;\n")
    assert script.startswith("\\set project dndsheet\n")
    assert "\\set pg_monitor off\n" in script
    assert "\\set pg_monitor on\n" in deploy_platform.psql_script("stats", good, "", pg_monitor=True)
    assert [p.pg_monitor for p in deploy_platform.load_projects(ROOT / "projects") if p.slug == "stats"] == [True]
    with pytest.raises(DeployError):
        deploy_platform.psql_script("dndsheet", {**good, "APP_PASSWORD": "x'; DROP ROLE postgres; --"}, "")


def test_platform_deploy_uses_the_committed_secrets(tmp: Path) -> None:
    for folder in ("postgres", "valkey", "edge", "projects"):
        shutil.copytree(ROOT / folder, tmp / folder)
    (tmp / "secrets" / "projects").mkdir(parents=True)
    (tmp / "secrets" / "terraform").mkdir()
    (tmp / "secrets" / "postgres.env").write_text("POSTGRES_PASSWORD=super\n", encoding="utf-8")
    (tmp / "secrets" / "valkey.env").write_text(f"VALKEY_ADMIN_PASSWORD={'k' * 32}\n", encoding="utf-8")
    for project in (tmp / "projects").glob("*.toml"):  # every project with a database needs its passwords
        (tmp / "secrets" / "projects" / f"{project.stem}.env").write_text(
            f"OWNER_PASSWORD={'o' * 32}\nAPP_PASSWORD={'a' * 32}\n", encoding="utf-8"
        )
    (tmp / "secrets" / "terraform" / "terraform.tfvars").write_text('server_ip = "203.0.113.10"\n', encoding="utf-8")
    server = FakeServer(
        {"Health.Status": "healthy", "authorized_keys": "ssh-ed25519 AAAAplatform root\n", "valkey-cli": "OK\nOK"}
    )
    projects = deploy_platform.load_projects(tmp / "projects")
    deploy_platform.Platform(server, projects, root=tmp).deploy()
    assert server.files["/opt/pg/.env"] == ("POSTGRES_PASSWORD=super\n", "600")
    provisioning = next(content for key, (content, _) in server.files.items() if key.startswith("stdin:"))
    assert "\\set app_password '" + "a" * 32 + "'" in provisioning
    assert "SERVER_IP=203.0.113.10\nDEFAULT_SITE=dnd.voronin.app" in server.files["/opt/edge/.env"][0]
    assert server.files["/root/.ssh/authorized_keys"][0].startswith("ssh-ed25519 AAAAplatform root\n")


def test_platform_refuses_an_empty_authorized_keys(tmp: Path) -> None:
    server = FakeServer({"authorized_keys": ""})
    with pytest.raises(DeployError, match="empty"):
        deploy_platform.Platform(server, [], root=tmp).keys()


def test_platform_dry_run_with_encrypted_secrets(tmp: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CI checks out the secrets as ciphertext: the dry run uses placeholders, a real run refuses."""
    for name in ("compose.yml", "postgresql.conf", "pg_hba.conf", "create-project.sql", "backup.sh"):
        (tmp / "postgres").mkdir(exist_ok=True)
        shutil.copy(ROOT / "postgres" / name, tmp / "postgres" / name)
    shutil.copytree(ROOT / "edge", tmp / "edge")
    for relative in ("postgres.env", "projects/dndsheet.env", "terraform/terraform.tfvars"):
        path = tmp / "secrets" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MAGIC + b"ciphertext")
    projects = deploy_platform.load_projects(ROOT / "projects")
    dry = deploy_platform.Server("server", "root", "22", Path("key"), dry_run=True)
    deploy_platform.Platform(dry, projects, root=tmp).deploy(("postgres", "databases", "edge"))
    assert "secrets/terraform/terraform.tfvars (encrypted: placeholder used)" in capsys.readouterr().out
    with pytest.raises(DeployError, match="encrypted"):
        deploy_platform.Platform(FakeServer(), projects, root=tmp).edge()


def test_platform_dry_run_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert deploy_platform.main(["--dry-run"]) == 0
    assert "would run: cd /opt/pg && docker compose up -d" in capsys.readouterr().out
    assert deploy_platform.main(["--dry-run", "--steps", "nope"]) == 1


def _valkey_root(tmp: Path, *projects: tuple[str, int | None]) -> Path:
    """A repository copy with the valkey/ files, the admin password and the given projects."""
    shutil.copytree(ROOT / "valkey", tmp / "valkey")
    (tmp / "projects").mkdir()
    (tmp / "secrets" / "projects").mkdir(parents=True)
    (tmp / "secrets" / "valkey.env").write_text(f"VALKEY_ADMIN_PASSWORD={'k' * 32}\n", encoding="utf-8")
    for slug, db in projects:
        line = f"valkey_db = {db}\n" if db is not None else ""
        (tmp / "projects" / f"{slug}.toml").write_text(
            f'slug = "{slug}"\ndomain = "{slug}.example.com"\n{line}', encoding="utf-8"
        )
        (tmp / "secrets" / "projects" / f"{slug}.env").write_text(
            f"VALKEY_PASSWORD={slug[0] * 32}\n", encoding="utf-8"
        )
    return tmp


def test_valkey_acl_locks_each_project_to_its_database() -> None:
    acl = deploy_platform.valkey_acl("k" * 32, [("beta", 2, "b" * 32), ("alpha", 1, "a" * 32)])
    lines = acl.splitlines()
    assert "user default off resetpass -@all" in lines
    alpha = next(line for line in lines if line.startswith("user alpha "))
    assert "resetdbs db=1 " in alpha and "&alpha:*" in alpha and alpha.endswith("+@all -@dangerous")
    assert lines.index(alpha) < lines.index(next(line for line in lines if line.startswith("user beta ")))
    assert "a" * 32 not in acl and "k" * 32 not in acl  # hashes only
    with pytest.raises(DeployError, match="alpha"):
        deploy_platform.valkey_acl("k" * 32, [("alpha", 1, "short")])
    with pytest.raises(DeployError, match="admin"):
        deploy_platform.valkey_acl("", [])


def test_load_projects_checks_valkey_db(tmp: Path) -> None:
    root = _valkey_root(tmp, ("alpha", 1), ("beta", None))
    assert [p.valkey_db for p in deploy_platform.load_projects(root / "projects")] == [1, None]
    beta = root / "projects" / "beta.toml"
    for bad in ("0", "32", "true", '"1"'):
        beta.write_text(f'slug = "beta"\ndomain = "b.example.com"\nvalkey_db = {bad}\n', encoding="utf-8")
        with pytest.raises(DeployError, match="valkey_db must be"):
            deploy_platform.load_projects(root / "projects")
    beta.write_text('slug = "beta"\ndomain = "b.example.com"\nvalkey_db = 1\n', encoding="utf-8")
    with pytest.raises(DeployError, match="same valkey_db"):
        deploy_platform.load_projects(root / "projects")


def test_platform_valkey_step(tmp: Path) -> None:
    root = _valkey_root(tmp, ("alpha", 1), ("beta", None))
    projects = deploy_platform.load_projects(root / "projects")
    server = FakeServer({"Health.Status": "healthy", "valkey-cli": "OK\nOK"})
    deploy_platform.Platform(server, projects, root=root).valkey()
    acl = server.files["/opt/kv/users.acl"][0]
    assert "user alpha on #" in acl and "db=1" in acl and "user beta" not in acl
    load = next(content for key, (content, _) in server.files.items() if key.startswith("stdin:"))
    assert load == f"AUTH admin {'k' * 32}\nACL LOAD\n"  # the password over stdin, never on argv
    assert not any("k" * 32 in line for line in server.log)
    assert not any("restart" in line for line in server.log)  # first deploy: nothing to compare


def test_load_projects_checks_owner_connection_limit(tmp: Path) -> None:
    (tmp / "projects").mkdir()
    toml = tmp / "projects" / "beta.toml"
    toml.write_text('slug = "beta"\ndomain = "b.example.com"\n', encoding="utf-8")
    assert deploy_platform.load_projects(tmp / "projects")[0].owner_connection_limit == 5
    toml.write_text('slug = "beta"\ndomain = "b.example.com"\nowner_connection_limit = 15\n', encoding="utf-8")
    assert deploy_platform.load_projects(tmp / "projects")[0].owner_connection_limit == 15
    for bad in ("0", "21", '"15"', "true"):
        toml.write_text(f'slug = "beta"\ndomain = "b.example.com"\nowner_connection_limit = {bad}\n', encoding="utf-8")
        with pytest.raises(DeployError, match="owner_connection_limit"):
            deploy_platform.load_projects(tmp / "projects")
    good = {"OWNER_PASSWORD": "a" * 32, "APP_PASSWORD": "b" * 32}
    assert "\\set owner_conn_limit 15\n" in deploy_platform.psql_script("beta", good, "", owner_limit=15)


def test_platform_postgres_restarts_on_conf_and_reloads_on_hba(tmp: Path) -> None:
    shutil.copytree(ROOT / "postgres", tmp / "postgres")
    (tmp / "secrets").mkdir()
    (tmp / "secrets" / "postgres.env").write_text("POSTGRES_PASSWORD=super\n", encoding="utf-8")

    def digest(name: str) -> str:
        text = lf((tmp / "postgres" / name).read_text(encoding="utf-8"))
        return deploy_platform.hashlib.sha256(text.encode()).hexdigest()

    conf, hba = digest("postgresql.conf"), digest("pg_hba.conf")
    cases = {  # remote (conf, hba) -> restart, reload
        (conf, hba): (False, False),
        ("0" * 64, hba): (True, False),
        (conf, "0" * 64): (False, True),
        ("", ""): (False, False),  # a first deploy: nothing to compare
    }
    for (remote_conf, remote_hba), (restart, reload) in cases.items():
        server = FakeServer(
            {
                "sha256sum /opt/pg/postgresql.conf": remote_conf,
                "sha256sum /opt/pg/pg_hba.conf": remote_hba,
                "Health.Status": "healthy",
            }
        )
        deploy_platform.Platform(server, [], root=tmp).postgres()
        assert any("docker compose restart postgres" in line for line in server.log) is restart
        assert any("pg_reload_conf" in line for line in server.log) is reload


def test_platform_valkey_restarts_only_when_the_config_changed(tmp: Path) -> None:
    root = _valkey_root(tmp)
    config = lf((root / "valkey" / "valkey.conf").read_text(encoding="utf-8"))
    same = deploy_platform.hashlib.sha256(config.encode()).hexdigest()
    for remote, restarts in ((same, False), ("0" * 64, True)):
        server = FakeServer({"sha256sum": remote, "Health.Status": "healthy", "valkey-cli": "OK\nOK"})
        deploy_platform.Platform(server, [], root=root).valkey()
        assert any("docker compose restart valkey" in line for line in server.log) is restarts


def test_platform_valkey_refuses_a_failed_acl_load(tmp: Path) -> None:
    root = _valkey_root(tmp)
    server = FakeServer({"Health.Status": "healthy", "valkey-cli": "WRONGPASS invalid username-password pair"})
    with pytest.raises(DeployError, match="ACL LOAD failed"):
        deploy_platform.Platform(server, [], root=root).valkey()


def test_platform_edge_uploads_each_projects_status_pages(tmp: Path) -> None:
    shutil.copytree(ROOT / "edge", tmp / "edge")
    projects = [
        deploy_platform.Project("dndsheet", "dnd.example.com", True, "", brand="dnd"),
        deploy_platform.Project("id", "id.example.com", True, ""),
        deploy_platform.Project("stats", "stats.example.com", True, ""),
        deploy_platform.Project("newbie", "newbie.example.com", False, ""),  # no pages of its own
    ]
    dry = FakeServer({"tfvars": ""})
    platform = deploy_platform.Platform(dry, projects, root=tmp)
    platform._secret = lambda relative, placeholder: placeholder  # type: ignore[method-assign]
    platform.edge()
    pages = tmp / "edge" / "status-pages"
    for slug, brand in (("dndsheet", "dnd"), ("id", "id"), ("stats", "stats"), ("newbie", "voronin")):
        for page in ("502.html", "503.html", "504.html", "deploy.html"):
            content, _ = dry.files[f"/opt/edge/status/{slug}/{page}"]
            assert content == (pages / brand / page).read_text(encoding="utf-8")
    assert not any(".deploying" in entry for entry in dry.log), "the platform never touches deploy flags"
    odd = deploy_platform.Project("x", "x.example.com", False, "", brand="nope")
    with pytest.raises(DeployError, match="brand 'nope'"):
        deploy_platform.status_pages(odd, pages)


def test_vendored_status_pages_match_their_version() -> None:
    pages = ROOT / "edge" / "status-pages"
    assert (pages / "VERSION").read_text(encoding="utf-8").startswith("voronin.app.brand ")
    for folder in (path for path in pages.iterdir() if path.is_dir()):
        assert sorted(page.name for page in folder.glob("*.html")) == [
            "502.html",
            "503.html",
            "504.html",
            "deploy.html",
        ]
    assert (pages / "voronin").is_dir(), "the fallback for projects without pages of their own"


# --- secrets ------------------------------------------------------------------------------


def _encrypted(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".gitattributes").write_text("* filter=git-crypt diff=git-crypt\n", encoding="utf-8")


def test_new_project_secrets_writes_matching_copies(tmp: Path) -> None:
    platform, app = tmp / "vps-infra", tmp / "myproj"
    _encrypted(platform / "secrets")
    _encrypted(app / "deploy" / "secrets")
    new_project_secrets.write_secrets("myproj", app, "MYPROJ_DATABASE_URL", rotate=False, root=platform)
    passwords = read_env(platform / "secrets" / "projects" / "myproj.env")
    app_url = read_env(app / "deploy" / "secrets" / "database.env")["MYPROJ_DATABASE_URL"]
    owner_url = read_env(app / "deploy" / "secrets" / "migrate.env")["MYPROJ_DATABASE_URL"]
    assert app_url == f"postgresql://myproj_app:{passwords['APP_PASSWORD']}@pg:5432/myproj"
    assert owner_url == f"postgresql://myproj:{passwords['OWNER_PASSWORD']}@pg:5432/myproj"
    assert passwords["APP_PASSWORD"] != passwords["OWNER_PASSWORD"]

    with pytest.raises(DeployError, match="--rotate"):
        new_project_secrets.write_secrets("myproj", app, "MYPROJ_DATABASE_URL", rotate=False, root=platform)
    new_project_secrets.write_secrets("myproj", app, "MYPROJ_DATABASE_URL", rotate=True, root=platform)
    assert read_env(platform / "secrets" / "projects" / "myproj.env") != passwords


def test_new_project_secrets_adds_valkey_without_touching_the_database(tmp: Path) -> None:
    platform, app = tmp / "vps-infra", tmp / "myproj"
    _encrypted(platform / "secrets")
    _encrypted(app / "deploy" / "secrets")
    (platform / "projects").mkdir()
    toml = platform / "projects" / "myproj.toml"
    toml.write_text('slug = "myproj"\ndomain = "m.example.com"\n', encoding="utf-8")
    new_project_secrets.write_secrets("myproj", app, "MYPROJ_DATABASE_URL", rotate=False, root=platform)
    before = read_env(platform / "secrets" / "projects" / "myproj.env")

    def valkey(rotate: bool = False) -> None:
        new_project_secrets.write_secrets(
            "myproj", app, valkey_url_env="MYPROJ_VALKEY_URL", rotate=rotate, root=platform
        )

    with pytest.raises(DeployError, match="valkey_db"):
        valkey()
    toml.write_text('slug = "myproj"\ndomain = "m.example.com"\nvalkey_db = 7\n', encoding="utf-8")
    valkey()
    after = read_env(platform / "secrets" / "projects" / "myproj.env")
    assert {key: after[key] for key in before} == before
    url = read_env(app / "deploy" / "secrets" / "valkey.env")["MYPROJ_VALKEY_URL"]
    assert url == f"redis://myproj:{after['VALKEY_PASSWORD']}@kv:6379/7"
    with pytest.raises(DeployError, match="--rotate"):
        valkey()
    valkey(rotate=True)
    rotated = read_env(platform / "secrets" / "projects" / "myproj.env")
    assert rotated["VALKEY_PASSWORD"] != after["VALKEY_PASSWORD"]
    assert rotated["APP_PASSWORD"] == before["APP_PASSWORD"]
    with pytest.raises(DeployError, match="nothing to do"):
        new_project_secrets.write_secrets("myproj", app, rotate=False, root=platform)


def test_new_project_secrets_refuses_unencrypted_folders(tmp: Path) -> None:
    platform, app = tmp / "vps-infra", tmp / "myproj"
    _encrypted(platform / "secrets")
    (app / "deploy" / "secrets").mkdir(parents=True)
    with pytest.raises(DeployError, match="git-crypt"):
        new_project_secrets.write_secrets("myproj", app, "MYPROJ_DATABASE_URL", rotate=False, root=platform)
    with pytest.raises(DeployError, match="UPPER_CASE"):
        new_project_secrets.write_secrets("myproj", app, "lower", rotate=False, root=platform)


# --- shared helpers -----------------------------------------------------------------------


def test_helpers(tmp: Path) -> None:
    env = tmp / "x.env"
    env.write_text("# comment\nA=1\nB = 'two'\n\nnot a pair\n", encoding="utf-8")
    assert read_env(env) == {"A": "1", "B": "two"}
    tfvars = tmp / "x.tfvars"
    tfvars.write_text('server_ip = "1.2.3.4" # the box\nssh_port = 22\n', encoding="utf-8")
    assert read_tfvars(tfvars) == {"server_ip": "1.2.3.4", "ssh_port": "22"}
    locked = tmp / "locked.env"
    locked.write_bytes(MAGIC + b"ciphertext")
    with pytest.raises(DeployError, match="git-crypt unlock"):
        ensure_plaintext(locked)
    with pytest.raises(DeployError, match="missing"):
        ensure_plaintext(tmp / "nope")
    assert lf("a\r\nb\n") == "a\nb\n"


def test_security_txt_expires_within_a_year_and_not_this_month() -> None:
    """RFC 9116: Expires is required, and should be under a year ahead. A month before it
    passes, this fails: move it a year on in edge/Caddyfile."""
    caddyfile = (Path(__file__).resolve().parents[1] / "edge" / "Caddyfile").read_text(encoding="utf-8")
    found = re.search(r"Expires: (\S+)", caddyfile)
    assert found, "edge/Caddyfile: security.txt has no Expires"
    expires = datetime.datetime.fromisoformat(found.group(1).replace("Z", "+00:00"))
    now = datetime.datetime.now(datetime.UTC)
    assert expires - now > datetime.timedelta(days=30), f"security.txt Expires {expires:%Y-%m-%d} is close: move it on"
    assert expires - now <= datetime.timedelta(days=366), "security.txt Expires is more than a year ahead"

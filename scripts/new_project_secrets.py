#!/usr/bin/env python3
"""Generate a project's database and Valkey passwords and write both copies (docs/platform.md § 4).

The owner chose to keep these passwords in git-crypt in both repositories: here (the platform
creates the roles and users with them) and in the project (it connects with them). This script
is the only thing that writes them, so the two copies can't come from different runs:

    python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --url-env DNDSHEET_DATABASE_URL
    python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --valkey-url-env DNDSHEET_VALKEY_URL
    python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --url-env DNDSHEET_DATABASE_URL --rotate

Each part is independent: adding Valkey to a project later leaves its database passwords alone.

Writes, for --url-env (PostgreSQL):
  vps-infra/secrets/projects/<slug>.env        OWNER_PASSWORD, APP_PASSWORD
  <app-repo>/deploy/secrets/database.env       <URL_ENV>=postgresql://<slug>_app:…@pg:5432/<slug>
  <app-repo>/deploy/secrets/migrate.env        <URL_ENV>=postgresql://<slug>:…@pg:5432/<slug>
and for --valkey-url-env (the project needs `valkey_db = N` in projects/<slug>.toml first):
  vps-infra/secrets/projects/<slug>.env        VALKEY_PASSWORD
  <app-repo>/deploy/secrets/valkey.env         <VALKEY_URL_ENV>=redis://<slug>:…@kv:6379/<N>

It refuses to write into a folder that git-crypt doesn't encrypt, and to replace existing
passwords without --rotate. After --rotate: commit both, platform deploy, then the project deploy.
"""

from __future__ import annotations

import argparse
import re
import secrets
import sys
import tomllib
from pathlib import Path

from vpslib import SLUG, DeployError, log, read_env

ROOT = Path(__file__).resolve().parents[1]
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
DATABASE_KEYS = ("OWNER_PASSWORD", "APP_PASSWORD")
VALKEY_KEYS = ("VALKEY_PASSWORD",)
ORIGIN = "from vps-infra/scripts/new_project_secrets.py"


def encrypted_folder(folder: Path) -> bool:
    """The folder has a .gitattributes that sends every file through git-crypt."""
    rules = folder / ".gitattributes"
    return rules.is_file() and "filter=git-crypt" in rules.read_text(encoding="utf-8")


def password() -> str:
    return secrets.token_urlsafe(32)


def valkey_db(slug: str, root: Path) -> int:
    path = root / "projects" / f"{slug}.toml"
    db = tomllib.loads(path.read_text(encoding="utf-8")).get("valkey_db") if path.is_file() else None
    if type(db) is not int:
        raise DeployError(f"projects/{slug}.toml has no valkey_db: add `valkey_db = N` (a free number) first")
    return db


def _write(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def write_secrets(
    slug: str,
    app_repo: Path,
    url_env: str | None = None,
    *,
    valkey_url_env: str | None = None,
    rotate: bool,
    root: Path = ROOT,
) -> list[Path]:
    if not SLUG.match(slug):
        raise DeployError("slug must be lowercase [a-z0-9_]")
    if not (url_env or valkey_url_env):
        raise DeployError("nothing to do: pass --url-env, --valkey-url-env or both")
    for name in (url_env, valkey_url_env):
        if name is not None and not ENV_NAME.match(name):
            raise DeployError("--url-env and --valkey-url-env must be UPPER_CASE variable names")
    platform_file = root / "secrets" / "projects" / f"{slug}.env"
    app_dir = app_repo / "deploy" / "secrets"
    for folder, where in ((root / "secrets", "vps-infra/secrets"), (app_dir, f"{app_repo.name}/deploy/secrets")):
        if not encrypted_folder(folder):
            raise DeployError(f"{where} has no git-crypt rule (.gitattributes): refusing to write passwords there")

    current = read_env(platform_file) if platform_file.exists() else {}
    parts: list[tuple[tuple[str, ...], list[Path]]] = []
    if url_env:
        parts.append((DATABASE_KEYS, [app_dir / "database.env", app_dir / "migrate.env"]))
    if valkey_url_env:
        db = valkey_db(slug, root)
        parts.append((VALKEY_KEYS, [app_dir / "valkey.env"]))
    existing = [str(path) for _, files in parts for path in files if path.exists()]
    existing += [f"{platform_file} ({key})" for keys, _ in parts for key in keys if key in current]
    if existing and not rotate:
        raise DeployError(f"already there: {', '.join(existing)} (use --rotate to replace)")

    written: list[Path] = [platform_file]
    if url_env:
        current["OWNER_PASSWORD"], current["APP_PASSWORD"] = password(), password()
        url = "postgresql://{role}:{secret}@pg:5432/{slug}"
        app_url = url.format(role=f"{slug}_app", secret=current["APP_PASSWORD"], slug=slug)
        owner_url = url.format(role=slug, secret=current["OWNER_PASSWORD"], slug=slug)
        _write(app_dir / "database.env", f"# the app role (data only); {ORIGIN}\n{url_env}={app_url}\n")
        _write(app_dir / "migrate.env", f"# the owner role, for migrations only; {ORIGIN}\n{url_env}={owner_url}\n")
        written += [app_dir / "database.env", app_dir / "migrate.env"]
    if valkey_url_env:
        current["VALKEY_PASSWORD"] = password()
        valkey_url = f"redis://{slug}:{current['VALKEY_PASSWORD']}@kv:6379/{db}"
        _write(
            app_dir / "valkey.env", f"# its own Valkey user and database; {ORIGIN}\n{valkey_url_env}={valkey_url}\n"
        )
        written.append(app_dir / "valkey.env")

    platform_file.parent.mkdir(parents=True, exist_ok=True)
    _write(
        platform_file,
        f"# {slug}: written by scripts/new_project_secrets.py\n"
        + "".join(f"{key}={current[key]}\n" for key in (*DATABASE_KEYS, *VALKEY_KEYS) if key in current),
    )
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("slug")
    parser.add_argument("--app-repo", type=Path, required=True, help="the project's repository, unlocked")
    parser.add_argument("--url-env", help="PostgreSQL: the variable the app reads, e.g. DNDSHEET_DATABASE_URL")
    parser.add_argument("--valkey-url-env", help="Valkey: the variable the app reads, e.g. DNDSHEET_VALKEY_URL")
    parser.add_argument("--rotate", action="store_true", help="replace existing passwords")
    args = parser.parse_args(argv)
    try:
        for path in write_secrets(
            args.slug, args.app_repo, args.url_env, valkey_url_env=args.valkey_url_env, rotate=args.rotate
        ):
            log(f"wrote {path}")
    except DeployError as error:
        sys.stderr.write(f"[secrets] error: {error}\n")
        return 1
    log("commit both repositories, then: platform deploy, project deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())

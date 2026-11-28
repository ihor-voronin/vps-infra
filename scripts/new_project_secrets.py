#!/usr/bin/env python3
"""Generate a project's database passwords and write both copies (docs/platform.md § 4).

The owner chose to keep DB passwords in git-crypt in both repositories: here (the platform
creates the roles with them) and in the project (it connects with them). This script is the
only thing that writes them, so the two copies can't come from different runs:

    python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --url-env DNDSHEET_DATABASE_URL
    python scripts/new_project_secrets.py dndsheet --app-repo ../dnd-sheet --url-env DNDSHEET_DATABASE_URL --rotate

Writes:
  vps-infra/secrets/projects/<slug>.env        OWNER_PASSWORD, APP_PASSWORD
  <app-repo>/deploy/secrets/database.env       <URL_ENV>=postgresql://<slug>_app:…@pg:5432/<slug>
  <app-repo>/deploy/secrets/migrate.env        <URL_ENV>=postgresql://<slug>:…@pg:5432/<slug>

It refuses to write into a folder that git-crypt doesn't encrypt, and to overwrite existing
files without --rotate. After --rotate: commit both, platform deploy, then the project deploy.
"""

from __future__ import annotations

import argparse
import re
import secrets
import sys
from pathlib import Path

from vpslib import SLUG, DeployError, log

ROOT = Path(__file__).resolve().parents[1]
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


def encrypted_folder(folder: Path) -> bool:
    """The folder has a .gitattributes that sends every file through git-crypt."""
    rules = folder / ".gitattributes"
    return rules.is_file() and "filter=git-crypt" in rules.read_text(encoding="utf-8")


def password() -> str:
    return secrets.token_urlsafe(32)


def write_secrets(slug: str, app_repo: Path, url_env: str, *, rotate: bool, root: Path = ROOT) -> list[Path]:
    if not SLUG.match(slug):
        raise DeployError("slug must be lowercase [a-z0-9_]")
    if not ENV_NAME.match(url_env):
        raise DeployError("--url-env must be an UPPER_CASE variable name")
    platform_dir = root / "secrets" / "projects"
    app_dir = app_repo / "deploy" / "secrets"
    for folder, where in ((root / "secrets", "vps-infra/secrets"), (app_dir, f"{app_repo.name}/deploy/secrets")):
        if not encrypted_folder(folder):
            raise DeployError(f"{where} has no git-crypt rule (.gitattributes): refusing to write passwords there")
    targets = [platform_dir / f"{slug}.env", app_dir / "database.env", app_dir / "migrate.env"]
    existing = [path for path in targets if path.exists()]
    if existing and not rotate:
        raise DeployError(f"already there: {', '.join(str(path) for path in existing)} (use --rotate to replace)")

    owner, app = password(), password()
    url = "postgresql://{role}:{secret}@pg:5432/{slug}"
    platform_dir.mkdir(parents=True, exist_ok=True)
    contents = {
        targets[
            0
        ]: f"# {slug}: written by scripts/new_project_secrets.py\nOWNER_PASSWORD={owner}\nAPP_PASSWORD={app}\n",
        targets[1]: f"# the app role (data only); from vps-infra/scripts/new_project_secrets.py\n"
        f"{url_env}={url.format(role=f'{slug}_app', secret=app, slug=slug)}\n",
        targets[2]: f"# the owner role, for migrations only; from vps-infra/scripts/new_project_secrets.py\n"
        f"{url_env}={url.format(role=slug, secret=owner, slug=slug)}\n",
    }
    for path, text in contents.items():
        with open(path, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("slug")
    parser.add_argument("--app-repo", type=Path, required=True, help="the project's repository, unlocked")
    parser.add_argument("--url-env", required=True, help="the variable the app reads, e.g. DNDSHEET_DATABASE_URL")
    parser.add_argument("--rotate", action="store_true", help="replace existing passwords")
    args = parser.parse_args(argv)
    try:
        for path in write_secrets(args.slug, args.app_repo, args.url_env, rotate=args.rotate):
            log(f"wrote {path}")
    except DeployError as error:
        sys.stderr.write(f"[secrets] error: {error}\n")
        return 1
    log("commit both repositories, then: platform deploy, project deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())

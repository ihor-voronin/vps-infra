#!/usr/bin/env python3
"""Copy the brand's edge pages (502, 503, 504, «updating») into edge/status-pages/, pinned.

The pages come from voronin.app.brand (docs/guide/errors.md § «Edge Caddy»), one folder per
brand slug (dnd, id, homebrew, lol, media, voronin). They are committed here, so a platform
deploy never fetches anything and every change to them goes through a PR:

    python scripts/sync_brand_pages.py --brand ../voronin.app.brand --ref 25365bb

The platform deploy's `edge` step uploads them to /opt/edge/status/<project slug>/: a
project's `brand` in projects/<slug>.toml says which folder (default: its slug, else voronin).
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from vpslib import DeployError, log

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "edge" / "status-pages"
#: Only what the edge answers itself; 4xx and 500 are the apps' own pages.
PAGES = ("502.html", "503.html", "504.html", "deploy.html")


def git(brand: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(brand), *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise DeployError(f"git {' '.join(args)}: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout


def sync(brand: Path, ref: str, target: Path = TARGET) -> list[str]:
    commit = git(brand, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    listing = git(brand, "ls-tree", "-d", "--name-only", f"{commit}:pages").decode().split()
    if not listing:
        raise DeployError(f"{ref}: no pages/ folder in the brand repository")
    if target.exists():
        shutil.rmtree(target)
    for slug in listing:
        (target / slug).mkdir(parents=True)
        for page in PAGES:
            (target / slug / page).write_bytes(git(brand, "show", f"{commit}:pages/{slug}/{page}"))
    (target / "VERSION").write_text(
        f"voronin.app.brand {ref} {commit}\n# written by scripts/sync_brand_pages.py: do not edit the pages here\n",
        encoding="utf-8",
        newline="\n",
    )
    return listing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--brand", type=Path, required=True, help="a checkout of voronin.app.brand")
    parser.add_argument("--ref", required=True, help="the brand version: a tag or a commit")
    args = parser.parse_args(argv)
    try:
        slugs = sync(args.brand, args.ref)
    except DeployError as error:
        sys.stderr.write(f"[brand] error: {error}\n")
        return 1
    log(f"edge/status-pages: {', '.join(slugs)} at {args.ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

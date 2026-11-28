#!/usr/bin/env python3
"""Terraform for the VPS (bootstrap, DNS) with the project list and the Cloudflare token set.

    python scripts/terraform.py plan
    python scripts/terraform.py apply

Builds TF_VAR_projects from projects/*.toml, reads CLOUDFLARE_API_TOKEN from
secrets/cloudflare.env and uses secrets/terraform/terraform.tfvars. After `apply`, commit
secrets/terraform (the state), or Terraform elsewhere will think nothing exists.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from deploy_platform import load_projects
from vpslib import DeployError, read_env

ROOT = Path(__file__).resolve().parents[1]


def terraform_env(root: Path = ROOT) -> dict[str, str]:
    projects = {project.slug: {"domain": project.domain} for project in load_projects(root / "projects")}
    token = read_env(root / "secrets" / "cloudflare.env").get("CLOUDFLARE_API_TOKEN", "")
    if not token:
        raise DeployError("secrets/cloudflare.env has no CLOUDFLARE_API_TOKEN")
    return {**os.environ, "TF_VAR_projects": json.dumps(projects), "CLOUDFLARE_API_TOKEN": token}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv) or ["plan"]
    terraform = shutil.which("terraform")
    if not terraform:
        sys.stderr.write("terraform not found (winget install --id Hashicorp.Terraform -e)\n")
        return 1
    try:
        env = terraform_env()
    except DeployError as error:
        sys.stderr.write(f"[terraform] error: {error}\n")
        return 1
    folder = ROOT / "terraform"
    subprocess.run([terraform, "init", "-input=false"], cwd=folder, env=env, check=True, stdout=subprocess.DEVNULL)
    command = [terraform, args[0], "-var-file=../secrets/terraform/terraform.tfvars", *args[1:]]
    return subprocess.run(command, cwd=folder, env=env, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())

"""What the deploy scripts share: logging, env files, git-crypt checks, the SSH connection.

Behaves the same on Windows and in GitHub Actions (Linux). `Server(dry_run=True)` prints
the commands instead of running them, and tests pass their own fake with the same methods.
"""

from __future__ import annotations

import re
import sys
import subprocess
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

MAGIC = b"\x00GITCRYPT\x00"
SLUG = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
#: Passwords from new_project_secrets.py: URL- and psql-safe without quoting.
PASSWORD = re.compile(r"^[A-Za-z0-9_-]{24,}$")


class DeployError(RuntimeError):
    """A deploy step can't continue; the message says what to do."""


def log(message: str) -> None:
    line = f"[deploy] {message}\n"
    stream = sys.stdout
    # A Windows console in cp1251 can't print "→" or "…": replace them, never crash a deploy.
    encoding = getattr(stream, "encoding", None) or "utf-8"
    stream.write(line.encode(encoding, "replace").decode(encoding))
    stream.flush()


def read_env(path: Path) -> dict[str, str]:
    """`KEY=value` lines (comments and blank lines skipped, quotes stripped)."""
    ensure_plaintext(path)
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def read_tfvars(path: Path) -> dict[str, str]:
    """Simple `key = "value"` lines of a terraform.tfvars."""
    ensure_plaintext(path)
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r'\s*([a-z_]+)\s*=\s*"?([^"#]*?)"?\s*(#.*)?$', line)
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def is_encrypted(path: Path) -> bool:
    """git-crypt ciphertext: the repository isn't unlocked here (CI without the key)."""
    with path.open("rb") as file:
        return file.read(len(MAGIC)) == MAGIC


def ensure_plaintext(path: Path) -> None:
    """The file exists and isn't git-crypt ciphertext (the repository is unlocked)."""
    if not path.is_file():
        raise DeployError(f"{path} is missing")
    if is_encrypted(path):
        raise DeployError(f"{path} is encrypted: run `git-crypt unlock` first")


def lf(text: str) -> str:
    """Files for the Linux server: LF only, whatever git on Windows checked out."""
    return text.replace("\r\n", "\n")


class Server:
    """SSH to the VPS. In dry-run mode every command is printed and nothing runs."""

    def __init__(self, host: str, user: str, port: str, key: Path, *, dry_run: bool = False) -> None:
        self.target = f"{user}@{host}"
        self.common = ["-i", str(key), "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes"]
        self.port = str(port)
        self.dry_run = dry_run

    def run(self, command: str, *, stdin: bytes | None = None, check: bool = True) -> str:
        if self.dry_run:
            log(f"would run: {command}" + (" (with input)" if stdin else ""))
            return ""
        result = subprocess.run(
            ["ssh", *self.common, "-p", self.port, self.target, command], input=stdin, capture_output=True, check=False
        )
        if check and result.returncode != 0:
            raise DeployError(f"on the server: {command}\n{result.stderr.decode('utf-8', 'replace')}")
        return result.stdout.decode("utf-8", "replace").strip()

    def put(self, local: Path, remote: str) -> None:
        if self.dry_run:
            log(f"would upload {local.name} → {remote}")
            return
        result = subprocess.run(
            ["scp", *self.common, "-P", self.port, str(local), f"{self.target}:{remote}"], check=False
        )
        if result.returncode != 0:
            raise DeployError(f"scp {local.name} failed")

    def write(self, remote: str, content: str, mode: str = "644") -> None:
        if self.dry_run:
            log(f"would write {remote} (mode {mode}, {len(content)} bytes)")
            return
        self.run(f"umask 077 && cat > {remote} && chmod {mode} {remote}", stdin=lf(content).encode("utf-8"))


def wait_for(
    check: Callable[[], bool], *, attempts: int, delay: float, sleep: Callable[[float], None] = time.sleep
) -> bool:
    for _ in range(attempts):
        if check():
            return True
        sleep(delay)
    return False


def https_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 — our own domains
            return response.status == 200
    except OSError:
        return False

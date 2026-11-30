#!/usr/bin/env bash
# Server setup for every project: Docker, firewall, swap, platform folders, key-only SSH sign-in.
# Idempotent: a repeated run breaks nothing, it only brings the server to the desired state.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

DISABLE_PASSWORD_LOGIN="${1:-true}"

# shellcheck source=/dev/null  # the file exists only on the server
. /etc/os-release
case "$ID" in
  ubuntu | debian) ;;
  *)
    echo "Unsupported OS: $ID (Ubuntu or Debian required)" >&2
    exit 1
    ;;
esac

apt-get update -q
apt-get install -yq ca-certificates curl gnupg ufw sqlite3 unattended-upgrades

# Docker from the official Docker repository (it has the compose v2 plugin).
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} ${VERSION_CODENAME} stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

# 2 GB swap: the box has 2.4 GiB of RAM shared by every project (PDF rendering in
# dnd-sheet peaks high).
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab

# Valkey forks to rewrite its AOF; without overcommit the fork can fail under memory pressure.
echo 'vm.overcommit_memory = 1' >/etc/sysctl.d/90-valkey.conf
sysctl -q -p /etc/sysctl.d/90-valkey.conf

# Firewall: SSH and web only.
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
# stats.voronin.app: node_exporter runs in the host network and listens on its bridge's
# gateway only; its VictoriaMetrics (on bridge br-stats, 172.30.0.0/24) scrapes it there.
ufw allow in on br-stats to 172.30.0.1 port 9100 proto tcp
ufw --force enable

# Platform folders (filled by scripts/deploy_platform.py).
install -d -m 0755 /opt/edge /opt/edge/sites
install -d -m 0700 /opt/pg /opt/pg/backups
# The data folder belongs to the image's postgres user (uid 70 in postgres:*-alpine): the
# entrypoint drops to it and must be able to enter the mount to create 18/docker.
install -d -m 0700 -o 70 -g 70 /opt/pg/data
# Valkey: the image's entrypoint hands /data to its own user (uid 999) on start.
install -d -m 0755 /opt/kv
install -d -m 0700 -o 999 -g 1000 /opt/kv/data

# dnd-sheet's data folder, mounted into its container (uid 10001) as DNDSHEET_DATA_DIR. Its
# data lives in PostgreSQL since 2026-11-28; the SQLite file and its daily backup are gone.
install -d -m 0755 /opt/dndsheet
install -d -m 0755 -o 10001 -g 10001 /opt/dndsheet/var
rm -f /etc/cron.daily/dndsheet-backup

# Key-only SSH sign-in. Terraform has just logged in with the key, so the key works.
if [ "$DISABLE_PASSWORD_LOGIN" = "true" ]; then
  install -d /etc/ssh/sshd_config.d
  # The old name from when dnd-sheet set the server up; kept so no second file appears.
  cat >/etc/ssh/sshd_config.d/10-dndsheet.conf <<'SSHD'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
SSHD
  sshd -t
  systemctl reload ssh 2>/dev/null || systemctl reload sshd
fi

echo "bootstrap: done"

#!/usr/bin/env bash
# One-time preparation of a fresh Ubuntu 22.04/24.04 server for memebot. Run as root:
#   ssh root@SERVER_IP 'bash -s' < deploy/server-setup.sh
# Creates an unprivileged user (uid 1000, matching the container), installs Docker from
# Ubuntu's own packages, enables the firewall (SSH only) and automatic security updates.
# Root login is NOT disabled here: run deploy/harden-ssh.sh after confirming the new user works.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# A freshly booted server often runs its own updates first: wait for the apt lock instead of failing.
APT="apt-get -y -o DPkg::Lock::Timeout=600"

echo "==> Updating packages"
$APT update
$APT upgrade
$APT install ufw unattended-upgrades ca-certificates docker.io
$APT install docker-compose-v2 || $APT install docker-compose-plugin

echo "==> Creating the bot user"
BOT_USER="$(getent passwd 1000 | cut -d: -f1 || true)"
if [ -z "$BOT_USER" ]; then
  BOT_USER=bot
  useradd --create-home --uid 1000 --shell /bin/bash "$BOT_USER"
fi
install -d -m 700 -o "$BOT_USER" -g "$BOT_USER" "/home/$BOT_USER/.ssh"
install -m 600 -o "$BOT_USER" -g "$BOT_USER" /root/.ssh/authorized_keys "/home/$BOT_USER/.ssh/authorized_keys"
usermod -aG docker "$BOT_USER"
systemctl enable --now docker

echo "==> Firewall: allow SSH only"
ufw allow OpenSSH
ufw --force enable

echo "==> Automatic security updates"
echo 'APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";' > /etc/apt/apt.conf.d/20auto-upgrades

echo
echo "Done. Docker: $(docker --version)"
echo "Log in from now on as: ssh $BOT_USER@<server-ip>"

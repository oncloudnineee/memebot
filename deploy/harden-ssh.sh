#!/usr/bin/env bash
# Run as root AFTER confirming `ssh bot@SERVER_IP` works with your key:
#   ssh root@SERVER_IP 'bash -s' < deploy/harden-ssh.sh
# Turns off password logins and direct root logins. Your current session stays open.
set -euo pipefail
cat > /etc/ssh/sshd_config.d/99-memebot-hardening.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
sshd -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd
echo "SSH hardened: key-only logins, no root login."

#!/bin/sh
# Lets the dev VM's Ansible reach the tailscale-gateway LXC (CTID 100) as
# root, so apt patching covers the one guest on the tailnet. Owner-run,
# from the dev VM: it uses the pve-hostconfig key to `pct exec` into the
# container, which is the owner's call to make (AGENTS.md, rule 3).
#
# Installs ~/.ssh/id_ed25519_homelab.pub (the public half only) into
# /root/.ssh/authorized_keys on the LXC, pinned to the dev VM's address and
# stripped of forwarding and PTYs with `restrict`. Idempotent: an existing
# identical line is left alone.
#
# Prints the LXC's ED25519 host key fingerprint, to compare with
# `ssh-keyscan -t ed25519 192.168.50.102 | ssh-keygen -lf -` before the
# first connection, and the Tailscale version and SSH setting (Tailworm,
# TS-2026-014..017, is fixed in 1.104.4).
set -eu

pub="$HOME/.ssh/id_ed25519_homelab.pub"
line="from=\"192.168.50.103\",restrict $(cat "$pub")"

case "$line" in
  *"'"*) echo "unexpected quote in $pub" >&2; exit 1 ;;
esac

{
  echo 'set -eu; umask 077'
  echo 'mkdir -p /root/.ssh; f=/root/.ssh/authorized_keys'
  echo "l='$line'"
  echo 'touch "$f"'
  echo 'grep -qxF "$l" "$f" || printf "%s\n" "$l" >> "$f"'
  echo 'echo "--- host key"'
  echo 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub'
  echo 'echo "--- tailscale"'
  echo 'tailscale version | head -1'
  echo 'tailscale debug prefs | grep -i runssh || true'
} | ssh pve-hostconfig pct exec 100 -- sh -s

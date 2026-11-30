# ansible/

Config that neither Flux nor OpenTofu reconciles:

- **The PVE host** (`192.168.50.101`) — the host-config layer named in
  `GITOPS.md` → "Scope: Flux manages the cluster, not the hypervisor":
  ZFS-adjacent host packages and config.
- **Guest patch policy** — the unattended-upgrades origins on
  `tailscale-gateway`. The guest installs updates itself, daily; this only
  sets what it is allowed to take. See `GITOPS.md` → *kured +
  unattended-upgrades*.

**Applies are run by hand from the dev VM, never automatically.** Same model
as `tofu/`: edit a file here, run one command, the command makes `.101`
match it. Nothing polls git and applies on its own — no cron, no AWX/Tower.

## Connecting

### `.101`

A dedicated key, `~/.ssh/id_ed25519_pve-hostconfig`, authenticates as root via
the `pve-hostconfig` alias in `~/.ssh/config` (per-machine, gitignored, not in
this repo). Kept separate from `id_ed25519_homelab` (the k3s/llm guests) since
`.101` is a materially more sensitive target. `inventory.ini` references the
alias by name only — no host, user, or key path is committed here.

### `tailscale-gateway` (CTID 100)

Root on `192.168.50.102` with `~/.ssh/id_ed25519_homelab`, through the
`tailscale-gateway` alias in `~/.ssh/config`. The key line on the LXC is
`from="192.168.50.103",restrict`: no forwarding, no PTY, which is all Ansible
needs. `../scripts/gateway-ansible-key.sh` installs it, owner-run, through
`pct exec`.

### The k3s nodes

Not in the inventory. Their sudo needs each node's password, and nothing here
stores one; they run Ubuntu's stock unattended-upgrades config, and kured
reboots them. Adding them means `--ask-become-pass`, and since `-K` sends
one password to every host, a run per password (`-l k3s-control`, then the
workers).

## Running it

```bash
cd ~/homelab/ansible
ansible-playbook site.yml --check --diff   # review first, like `tofu plan`
ansible-playbook site.yml --diff           # apply
```

`-l proxmox` or `-l gateway` runs one play.

A `--check` run that proposes changes to `sanoid.conf` means the live file on
`.101` has drifted from what's in git — resolve that before applying anything.
An apply should be followed by a second `--check --diff`, which must report no
changes; that is the idempotency proof, not the first run.

## What's here

- `roles/sanoid/` — installs the `sanoid` package, renders
  `/etc/sanoid/sanoid.conf` from the config documented in `../SANOID.md`
  (tabs, not spaces — sanoid's parser silently ignores space-indented keys),
  and enables `sanoid.timer`.
- `roles/unattended-upgrades/` — installs `unattended-upgrades`, turns on the
  daily runs, adds `unattended_extra_origins` (per group, in `group_vars/`)
  and sets `Automatic-Reboot "false"`.

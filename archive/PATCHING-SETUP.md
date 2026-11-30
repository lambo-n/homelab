# Patching setup

> 📦 **Archived 2026-11-30.** How guest patching and reboots were automated,
> and why it ended up automatic rather than pinned. Current state:
> [../GITOPS.md](../GITOPS.md#kured--unattended-upgrades),
> [../GPU-VM.md](../GPU-VM.md#reboots).

## 2026-11-30 — automatic updates and reboots

### Trigger

Tailworm: eleven Tailscale and headscale flaws published 2026-10-23, the core
one letting any user allowed to log in through Tailscale SSH become root via
Unix socket forwarding. Fixed in Tailscale 1.104.4 (2026-10-28, bulletins
TS-2026-014..017). Not exploitable without an existing login; Tailscale
disputes the "worm" label. The owner had already updated the gateway by hand
(1.104.7) the week before. The point of the work was to stop the next one
depending on that.

### The ask, and why it changed

The starting request was Ansible running `apt` on the VMs with pinned
versions, against supply-chain attacks, from a VM picked for it. Three
findings reshaped that:

- **Most of it already existed.** The three k3s nodes and `llm` had Ubuntu's
  stock unattended-upgrades on and running daily (release, `-security`,
  ESM). The gap was elsewhere.
- **The gateway had nothing.** `unattended-upgrades` was not installed on
  CTID 100, the one guest on the tailnet and the only one running Tailscale.
  Ten Ubuntu security packages were pending (krb5, expat, rsync, rsyslog and
  others). The dev VM also had no key into it.
- **Nothing rebooted.** All three k3s nodes had kernel `6.8.0-151` installed
  and `-149` running, six days up; `llm` had `7.0.0-44` waiting.

Pinning in git and automatic patching pull against each other: a pin makes
every fix wait for a person, which is the delay Tailworm showed. The split
chosen instead is by source: Canonical-signed pockets auto-update with no lag,
Tailscale's repo auto-updates on the gateway only, and the Intel GPU repos on
`llm` stay out of `Origins-Pattern`. The year's actual supply-chain worms
(Shai-Hulud variants, TeamPCP) hit npm, PyPI and Docker Hub, not apt.

### Where Ansible runs

The dev VM, which already ran the `ansible/` layer and held one-way keys to
the guests. Rejected: the gateway (the tailnet edge holding keys to
everything), a k3s node (patching itself and its peers), `llm`, and a new
dedicated VM (a second holder of every key, still driven from the dev VM).

The gateway got `id_ed25519_homelab` as root with
`from="192.168.50.103",restrict`, installed by the owner with
`scripts/gateway-ansible-key.sh` through `pct exec`. Host key fingerprint
compared against `ssh-keyscan` before first use. Verified: Ansible ping
returns `pong`; `ssh -R` is refused (`remote port forwarding failed`).

### k3s sudo, and why no passwords are stored

The k3s nodes' users need a password for `sudo` (control's differs from the
workers'). Options weighed:

- **`--ask-become-pass` each run:** fine by hand, but not automatable.
- **NOPASSWD scoped to apt:** doesn't work and isn't a scope. Ansible's become
  runs `/bin/sh -c python…`, never matching a command rule, and `apt-get -o
  DPkg::Pre-Invoke=` runs anything, so it is root.
- **Passwords in SOPS:** decrypted by `age.key` on the same VM, so no better
  than NOPASSWD, and in a public repo.

None was needed: unattended-upgrades already runs as root on each node, and
reboots moved into the cluster with kured. Ansible ended up touching only the
gateway.

### kured and the Postgres PDBs

Both CNPG primaries (`postgres-cnpg-1`, `voice-db-1`) run on `k3s-worker2`
as single instances, with PodDisruptionBudgets at 0 allowed disruptions, so a
full drain of that node would never finish. `drainPodSelector:
"!cnpg.io/cluster"` leaves them out; checked against the live node, it
excluded exactly those two pods and selected the other 17. The reboot then
stops Postgres via systemd, the path `scripts/homelab-shutdown.sh` already
relies on. Window 03:00–06:00 `America/Los_Angeles`, the owner's choice.

### llm: a timer script, not unattended reboots

unattended-upgrades' own `Automatic-Reboot` was the simpler option, but it
can't see the card and would cut off long overnight GPU jobs. The owner
picked a script, `scripts/llm/llm-reboot`, gated on mode, GPU holders, in-flight
requests and 30 quiet minutes of llama token counters. Livepatch was
considered as a complement (free for five machines on Ubuntu Pro) and not
taken: it needs an account and token, covers only high/critical CVEs, and
its support for the 7.0 HWE kernel was not confirmed.

Tested before enabling: a process holding `/dev/dri/renderD128` from an SSH
session blocked it (`GPU held by sleep (session-1225.scope)`); a copy with
the window and quiet time removed reached `rebooting` under `--dry-run`.

The first reboot onto `7.0.0-44` was done by hand, watched: `xe` bound the
card, GuC 70.72.1 loaded from the override on both GTs, fast, router,
whisper and the proxy came back (`whisper_up 1`), `llama-fast` answered a
chat request at 62 tok/s, and `llm-reboot --dry-run` reported `no reboot
required`. The timer was enabled then.

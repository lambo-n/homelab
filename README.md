# Homelab

A three-node k3s cluster on a single Proxmox host, reconciled by Flux from this
repository. It is general-purpose infrastructure — somewhere to run whatever is
better off on hardware in the house than on someone else's platform. The platform
underneath (Flux, secrets, storage, observability, backups) is shared; the
workloads on top of it come and go.

This file describes **the hardware, the platform, and what each piece of software
actually does**. For the flags, gotchas and open items on any of those pieces, read
[`GITOPS.md`](GITOPS.md) — it is organised by tool and holds everything that has
already gone wrong here, with dates.

---

## What runs on it

Everything currently deployed, one entry each. This is the section that grows as
workloads are added; the shared platform components are described further down
under [The stack](#the-stack).

| Workload | What it is for | Namespace | Reached at |
|---|---|---|---|
| **Voice assistant** | Home Assistant and its recorder database, orchestrating an ESP32-S3 satellite against the speech and LLM services on VM 105 | `voice` | `:8123` on any node IP (LAN only) |
| **Sunfire** | Object storage and relational data for the `sunosrs.cc` Cloudflare Worker | `sunfire` | `minio-api.sunosrs.cc`, `db.sunosrs.cc` |
| **Observability** | Prometheus, Alertmanager and Grafana for the cluster, the Flux stack and VM 105 | `observability` | `:80` on any node IP (LAN only) |
| **Transcribe** | A personal mp3-to-text tool over HTTP, calling VM 105's whisper.cpp for the owner's own schoolwork | `transcribe` | `:8000` on any node IP (LAN only) |
| **Search** | SearXNG, a metasearch backend for a `web_search` tool the LLM presets on VM 105 call | `search` | `:8080` on any node IP (LAN only) |
| **Jellyfin** | Media server for the owner's film and TV library on `sas-pool`, filled over the `[data]` Samba share | `media` | `:8096` on any node IP (LAN and tailnet) |

Adding one means a directory under `kubernetes/apps/`, its own `ks.yaml`, and a row
above.

Not everything here is a Kubernetes workload. **VM 105** runs the GPU and the
local inference stack — `llama.cpp` on an Intel Arc Pro B70, plus the
speech-to-text and text-to-speech services the voice assistant calls, a
FLUX.2 image-generation mode that takes the whole card, and a Stable Audio 3
instrumental-music mode through audio.cpp — outside the cluster entirely.
See [`GPU-VM.md`](GPU-VM.md) and [`VOICE.md`](VOICE.md).

### Voice assistant — Home Assistant plus VM 105

A Waveshare ESP32-S3 satellite listens for a wake word on-device and hands
everything after it to Home Assistant in the `voice` namespace, which calls
whisper.cpp, Piper and `llama-fast` on VM 105. Nothing in this path leaves the
LAN: no cloud speech service, no tunnel, no account anywhere.
→ [`VOICE.md`](VOICE.md)

### Transcribe — mp3-to-text over the LAN

A small FastAPI service in the `transcribe` namespace: `POST` an audio file to
`/transcribe` on `:8000` (any node IP) and get back JSON transcript text. It
speaks the Wyoming protocol to `wyoming-whisper` on VM 105 — the same STT
backend the voice assistant uses — over the path already allowed from the
three k3s node IPs, so nothing new is opened on VM 105's firewall.
`whisper-server` itself serializes requests behind one GPU, so a long
transcription can delay a Doofus voice command behind it in the queue; this is
accepted as a rare, low-cost tradeoff rather than something worth engineering
around. No auth: LAN-reachable on purpose, same posture as the rest of the
voice stack. No custom container image is built for it — a stock Python slim
image installs `ffmpeg` and its Python deps at pod start.
→ `GITOPS.md` → *transcribe-api*

A CLI client is served from the same service rather than copied to each
device by hand: `curl -O http://192.168.50.104:8000/transcribe.sh && chmod +x
transcribe.sh`. The service is deliberately LAN-only, so a device that isn't
on the LAN (a laptop on the tailnet away from home) instead runs
`scripts/transcribe-remote.sh`, which relays the audio through an SSH session
to the dev VM rather than opening the service to the tailnet.

### Jellyfin — the media library

Jellyfin in the `media` namespace serves a film and TV library from
`sas-pool`. Media gets there through the `[data]` Samba share the owner
already mounts: anything copied into its `media/` folder appears to
Jellyfin, which mounts that dataset read-only over NFS. It transcodes on the
CPU, because the only GPU in the host belongs to VM 105, so clients that
direct-play (the Jellyfin apps on a TV, a browser on the LAN) are the
intended path and a 4K re-encode is not.
→ `GITOPS.md` → *jellyfin*, [`SAS-STORAGE.md`](SAS-STORAGE.md) → *Jellyfin*

### Sunfire — backing a Cloudflare Worker

[`sunosrs.cc`](https://sunosrs.cc) is a React SPA plus a Cloudflare Worker for an
Old School RuneScape clan. Cloudflare is a poor place to store a few hundred
megabytes of guide screenshots and GIFs, and a worse place to keep relational
data, so the Worker offloads both here:

| The Worker needs | This homelab provides | Reached at |
|---|---|---|
| Blob storage for guide media | **MinIO**, S3-compatible | `minio-api.sunosrs.cc` |
| Structured guide metadata | **PostgreSQL** behind **PostgREST** | `db.sunosrs.cc` |

Both hostnames are Cloudflare Access–gated and reached through an outbound-only
tunnel — there is no port forwarding and no inbound firewall rule anywhere.

> The standing decisions that follow from the data's value: **off-site backup** is a monthly restic copy to Backblaze B2, and the Worker environments share one Access service token on purpose. See [`GITOPS.md`](GITOPS.md).

---

## Operating assumptions

These hold for anything deployed here, not just for what happens to be running today.

**100% uptime is not guaranteed.** It is a machine in a house — prone to infrequent
power outages, and taken down by hand for maintenance. Consumers have to treat an
unreachable cluster as a normal state rather than an incident: the Sunfire Worker
serves a graceful `503` rather than a `500` and falls its image components back
cleanly. That single fact shapes an unusual number of decisions in `GITOPS.md`: it
is why secrets the cluster needs to boot stay in git rather than in a cloud vault,
and why alerting deliberately pushes nothing anywhere.

**Nothing is exposed inbound.** Public reachability is opt-in per workload, through
the cloudflared tunnel and behind Cloudflare Access. Everything else — Grafana,
Home Assistant, the inference API on VM 105 — is LAN-only and deliberately kept
off the tunnel.

**The repository is the desired state, and it is also the practice.** The migration
from hand-applied YAML to a fully reconciled cluster is recorded phase by phase at
the bottom of `GITOPS.md`; new workloads are expected to arrive the same way.

---

## Hardware

**One physical machine.** Everything below is a guest on it, which makes the host
a single failure domain and is the constraint behind most of the architecture.

### The host

| | |
|---|---|
| Proxmox VE | `192.168.50.101` (`pve`) |
| Also runs | the **NFS server** exporting `/archive-pool` |
| VM disks | `local-lvm` — LVM-thin on a **Dell BOSS-S2** pair of M.2 **SATA** SSDs in *hardware* RAID1, 130.2 GiB (free space: `pvesm status`, or `host_lvm_thinpool_data_percent`) |
| Bulk storage | `archive-pool` — ZFS **3-way mirror** of 1.92 TB SATA SSDs, 1.68 TiB usable · `sas-pool` — ZFS **RAIDZ1** of 3 × 3.84 TB SAS SSDs, **6.85 TiB usable** |
| Also on SATA | `llm-pool` — a single 1.92 TB SSD (`sde`), no redundancy, holding VM 105's model weights |
| Unallocated | 1 × 1.92 TB SATA SSD (`sdf`), cold spare for `archive-pool` |

*Host storage figures come from `pvesm status` on the host console. The dev VM
has no route to the pool, but capacities can be re-read over the Proxmox API on
`:8006` — devices and controllers cannot.*

Every guest root disk has `discard=on`, so `fstrim` inside a guest returns freed
blocks to the thin pool; each guest's weekly `fstrim.timer` does it, and after a
large deletion `sudo fstrim -av` does it at once. Without discard the pool only
grows, because LVM-thin never reclaims blocks the guest has stopped using. A
change to a disk's `discard` takes effect at the next full VM restart
(`qm reboot`), not a guest-side reboot.

> ⚠️ **`local-lvm` is not NVMe and not an OS-level RAID.** It is a Dell BOSS-S2 card presenting two M.2 SATA SSDs as one hardware-mirrored virtual disk. The distinction is operational, not pedantic — **the OS cannot see the member disks**: no `/proc/mdstat` entry, no `zpool status`, and `smartctl /dev/sda` reads the *virtual* disk. A failed half of the boot mirror surfaces only in iDRAC or the BOSS CLI, which nothing here checks. The host's own node-exporter and `smartctl_exporter` are scraped ([`HOST-MONITORING.md`](HOST-MONITORING.md)), but they see the virtual disk too. See [`HARDWARE.md`](HARDWARE.md#sda--local-lvm--the-boot-device-and-a-correction).

> The three SAS SSDs are **`sas-pool`**, RAIDZ1 (6.85 TiB usable) on the Proxmox host under `sanoid`, exported via Samba for single-user LAN-only access. See [`SAS-STORAGE.md`](SAS-STORAGE.md).

> **This table names no devices.** Models, capacities, serials, `by-id` paths,
> free capacity and the controller topology are recorded in
> [`HARDWARE.md`](HARDWARE.md), filled in 2026-09-09. Anything that needs a
> *device* rather than a pool (adding a pool, replacing a member, controller
> passthrough) starts there.

### Guests

| Guest | Type | VMID/CTID | IP | Resources |
|---|---|---|---|---|
| `tailscale-gateway` | LXC | 100 | `.102` | 1 GiB RAM, 8 GiB disk, unprivileged |
| `dev` | VM | 101 | `.103` | the workstation this repo lives on |
| `k3s-control` | VM | 102 | `.104` | 2 vCPU, 8 GiB RAM, 12.94 GiB root |
| `k3s-worker1` | VM | 103 | `.105` | 4 vCPU, 128 GiB RAM, 30.2 GiB root |
| `k3s-worker2` | VM | 104 | `.106` | 4 vCPU, 128 GiB RAM, 17.83 GiB root |
| `llm` | VM | 105 | `.107` | 8 vCPU (`host`), 128 GiB RAM (pinned — passthrough), 32 GiB root, 1400 GiB models disk on `llm-pool`, **Intel Arc Pro B70 passed through whole**. The only guest authored in tofu rather than imported. See [`GPU-VM.md`](GPU-VM.md) |
| `win11` | VM | 106 | `.108` | Windows 11 workstation for the owner's remote sysadmin work for DeKalb. 4 vCPU (`host`), 8 GiB RAM, 256 GiB disk on `sas-vm` (`sas-pool`), OVMF with Secure Boot keys enrolled and a vTPM 2.0, QEMU guest agent enabled (`qm agent 106 ping` returns nothing when healthy). Not in OpenTofu state |

> **VMID + 2 = last octet holds for the VMs by coincidence, not by rule** —
> the LXC at CTID 100 sits outside that run. Do not rely on it.

The first six are in OpenTofu state with `prevent_destroy`; `win11` is not
yet ([`BACKLOG.md`](BACKLOG.md)). Five were imported, each
body generated from the live guest rather than hand-written; `llm` is the one
authored here and created by `tofu apply`. 256 GiB of worker RAM against ~1% CPU and
<1% memory utilisation is the reason "we have headroom" never appears as an
argument in `GITOPS.md`; the scarce resource here is **disk**, not compute.

### Where data actually sits

| Data | Lives on | Via |
|---|---|---|
| Guide media (MinIO) | `archive-pool` | NFS PV, 1 TiB nominal, `Retain` |
| PGDATA (CloudNativePG) | `archive-pool` | a 64 GiB **zvol** attached to `k3s-worker2` as a block device, ext4, mounted at `/var/lib/rancher/k3s/storage` |
| Postgres backups | `archive-pool` | into MinIO, which is itself on the pool |
| **Off-site copy** | **Backblaze B2** | monthly restic snapshot of the database (`pg_dump`) and guide media, client-side encrypted. The only copy that survives losing the host |
| Prometheus TSDB | `k3s-worker1` root disk | `local-path`, capped by `retentionSize` |
| LLM model weights | `llm-pool` (single disk, `sde`) | 1400 GiB zvol attached to VM 105 as `/models` (ext4, `largefile4`). **No redundancy, no snapshots** — weights are re-downloadable |
| SSH session logs (a daemon on the gateway, not Tailscale's recorder) | `archive-pool` | `/archive-pool/ts-ssh-records`, bind-mounted into CTID 100 as `/var/log/ts-ssh-records` |
| Windows 11 workstation (VM 106) | `sas-pool` | `sas-pool/vm/vm-106-disk-*` (EFI vars, 256 GiB system disk, vTPM state) through the `sas-vm` storage, under sanoid via `sas-pool/vm`'s `recursive = yes` |
| Personal storage | `sas-pool` | `/sas-pool/data`, native host RAIDZ1 under sanoid, exported via Samba (`[data]`) |
| Jellyfin library | `sas-pool` | `sas-pool/data/media` (500 GiB reserved), the `media/` folder of the `[data]` share; NFS read-only to the k3s nodes. A week of snapshots, not six months |
| Jellyfin cache, transcodes, metadata images | `sas-pool` | `sas-pool/jellyfin`, NFS read-write, no snapshots (all regenerable) |
| Jellyfin database and settings | `k3s-worker1` root disk | `local-path`, small: metadata images live on NFS |

> ⚠️ **Destroying or rebuilding `archive-pool` takes `k3s-worker2`'s database disk with it** (PGDATA is a zvol on that pool), so pool work requires that VM stopped first.

### Network

Flat `192.168.50.0/24`, gateway `.1`. No VLANs, no BGP, nothing to peer with.
The homelab's addresses (`.101`–`.108`) are the only static IPs on the
network; every other device takes a DHCP lease. A new guest's address goes
in the *Guests* table before it is set.

- **Inbound from the internet:** none. The only path in is the outbound cloudflared
  tunnel, gated by Cloudflare Access.
- **Inbound on the LAN:** Traefik on `:80`/`:443` via k3s' klipper LoadBalancer,
  which answers on **all three** node IPs.
- **Remote administration:** Tailscale. The `tailscale-gateway` LXC is the only
  homelab node on the tailnet (the other members are the owner's laptop and home
  PC). It offers an exit node and advertises an **approved subnet route for
  `192.168.50.0/24`**, so there are two ways in, with different properties:

  | Path | What it reaches | Logged? |
  |---|---|---|
  | `ProxyJump` SSH through the gateway | a shell on a guest | yes — `/var/log/ts-ssh-records` |
  | The subnet route, from a tailnet device running `--accept-routes` | only what [`tailscale/policy.hujson`](tailscale/policy.hujson) grants: PVE `:8006` and Samba `:445`, iDRAC `:443` on `.33`, Traefik `:80`, HA `:8123`, SearXNG `:8080` and Jellyfin `:8096` on `.104`, and the LLM router `:8080`/`:8082`/`:8083` on `.107`. Everything else is denied | no |

  > ⚠️ **Session logs cover the SSH path only.** A routed request to a granted
  > port opens no SSH session and leaves no log. The policy limits where the
  > route goes; it does not make that access recorded. See
  > [`GITOPS.md`](GITOPS.md#tailscale-host).

- **The dev VM (`.103`) accepts SSH from the gateway only** (2026-09-17). `ufw`:
  default deny incoming, allow `22/tcp` from `192.168.50.102` and `9100/tcp`
  (node-exporter) from the three k3s nodes. Verified from `llm`
  and `k3s-worker1` that `:22` and rpcbind `:111` are blocked, and that the VM's
  outbound traffic (kubectl, GitHub, SSH to guests, HA, llama) still works. Tailnet
  traffic through the subnet route *also* arrives as `.102`, so this rule cannot
  tell ProxyJump from a routed tailnet device; the key check (only the owner's two
  GitHub keys) is what separates them. The tailnet policy grants no routed
  access to `.103`, so only the ProxyJump hop reaches it. Rescue if locked out:
  the PVE console,
  `sudo ufw disable`.
- **`win11` (VM 106, `.108`) has no remote-access service.** RDP, SSH and
  WinRM are closed, and the tailnet policy grants nothing on `.108`. The
  Proxmox console (`:8006`, which the tailnet does grant) is the way in,
  from the LAN or a tailnet device.
- **SSH from the dev VM to guests is one-way.** Its own key,
  `~/.ssh/id_ed25519_homelab`, is in `authorized_keys` on `llm` and the three k3s
  nodes, pinned with `from="192.168.50.103"`, and on `tailscale-gateway` as
  root with `from="192.168.50.103",restrict` for Ansible
  ([`scripts/gateway-ansible-key.sh`](scripts/gateway-ansible-key.sh)). No
  guest holds a key the dev VM accepts. The Proxmox host takes a separate key,
  `id_ed25519_pve-hostconfig` ([`ansible/README.md`](ansible/README.md)).

---

## How a public request reaches a workload

Sunfire is the only workload on the tunnel today, so its path is the worked example;
anything published later joins the same chain.

```mermaid
flowchart LR
  subgraph internet["Internet"]
    browser["browser"]
  end
  subgraph cf["Cloudflare"]
    worker["Worker<br/>sunosrs.cc"]
    access["Access<br/>service-token check"]
  end
  subgraph k3s["k3s · sunfire namespace"]
    cfd["cloudflared pod"]
    minio["minio:9000<br/>guide media"]
    pgrst["postgrest:3000"]
    pg["postgres-cnpg-rw"]
  end
  browser -- "HTTPS" --> worker
  worker -- "HTTPS + Access token<br/>minio-api / db.sunosrs.cc" --> access
  access -- "tunnel, outbound-only" --> cfd
  cfd -- "http:9000" --> minio
  cfd -- "http:3000" --> pgrst
  pgrst -- "tcp:5432" --> pg
```

The Worker is the only client of either hostname; browsers never address
`minio-api` or `db` directly.

Two consequences worth knowing before debugging anything:

- **A `403` from either hostname is not a health check.** Access rejects at the
  edge, *before* the tunnel, so a `403` looks identical whether the origin is
  healthy, broken or absent. The honest end-to-end test is the Worker itself,
  because it holds the Access service token.
- **`401` from PostgREST is correct.** The `anon` role is revoked; unauthenticated
  callers are supposed to be turned away.

---

## The stack

Every component, what it actually does here, and where its configuration lives.
Versions are the ones running now.

### Reconciliation

**flux-operator** `v0.59.0` — installs and manages Flux itself from a
`FluxInstance` CR, so the reconciler is declarative rather than a `flux bootstrap`
side effect. Its own install is the one imperative step in the whole system; it is
the thing that starts everything else.
→ `bootstrap/flux/flux-instance.yaml`

**Flux** `v2.9.5`, four controllers — source, kustomize, helm, notification. Polls
this repo over SSH every **1m** with a read-only deploy key and applies
`kubernetes/flux/cluster`, which fans out to one `Kustomization` per app, each
re-applying what was fetched every 30m. There is no webhook, so a push to `main`
lands within about a minute — drilled 2026-09-08, see `GITOPS.md`. Decrypts
SOPS files inline. Image automation controllers are deliberately **not** installed;
Renovate owns updates.
→ `kubernetes/flux/cluster/`, one `ks.yaml` per app

**Renovate** — opens PRs for every dependency: container images, Helm charts,
GitHub Actions, mise tools, OpenTofu providers. Runs as a self-hosted GitHub Action
on a daily cron (10:00 UTC) and on any push that changes its own config. **Minor,
patch and digest bumps automerge; majors always wait for a human** — with two
exceptions: `kubectl`, whose "minor" spans Kubernetes minors, and 0.x deps, where
the minor *is* the breaking boundary. GitHub Actions and mise tools also wait
3 days after release, so a compromised release has time to be caught before it
reaches CI or the dev VM. Every update opens a PR and waits on CI:
every Kustomization is built and every Helm chart rendered at its pinned version,
on the PR and on the `renovate/**` branch, before Renovate merges it.
→ `.renovaterc.json5`, `.renovate/`, `.github/workflows/`

### Secrets

**SOPS + age** — encrypts every secret that the cluster needs in order to boot,
in this repo. Only payloads are encrypted, so resource metadata stays readable in
diffs. Flux decrypts at apply time using an in-cluster key. This is what makes a
cold start need no network beyond GitHub.
→ `.sops.yaml`, `*.sops.yaml`, `age.key` (gitignored)

**Infisical** `v0.11.22` — system of record for the *other* class of secret: the
ones that must stay byte-identical between this cluster and two Cloudflare Worker
environments. The operator materialises them into Kubernetes Secrets.
→ `kubernetes/apps/infisical/`, `kubernetes/apps/sunfire/infisical/`

| Class | Which keys | Home | Why there |
|---|---|---|---|
| Cluster-only | MinIO root, `POSTGRES_PASSWORD`, `PGRST_DB_URI`, tunnel credentials | **SOPS**, in git | Cold boot must not depend on a cloud service |
| Cross-boundary | `PGRST_JWT_SECRET`, 4× scoped MinIO Worker keys | **Infisical** | One value, three consumers, must never drift |

**Reloader** `v1.4.25` — restarts a workload when a Secret or ConfigMap it
references changes. This is a **correctness** component, not a convenience: env
vars from a `secretKeyRef` are read once at container start, so without it a
rotated secret reports success everywhere and changes nothing.
→ `kubernetes/apps/reloader/`

### Patching

**unattended-upgrades** — every Ubuntu guest installs updates from Ubuntu's
release and `-security` pockets daily, on its own, as root. Tailscale's repo is
added on `tailscale-gateway` only, so a Tailscale security release lands within
a day. Third-party repos elsewhere (the Intel GPU stack on `llm`) are left out
and updated by hand. On `tailscale-gateway` the policy is set by Ansible; the
others run Ubuntu's defaults.
→ `ansible/roles/unattended-upgrades/`, `GITOPS.md` → *kured + unattended-upgrades*

**kured** — reboots a k3s node when `/var/run/reboot-required` appears: cordon,
drain, reboot, uncordon, one node at a time, 03:00–06:00 Pacific. The CNPG
Postgres pods are left out of the drain; the reboot stops them cleanly.
→ `kubernetes/apps/kured/`

**llm-reboot** — the same job for `llm`, which is outside the cluster: a timer
on the VM reboots it in the same window, and only when the card is idle and in
normal mode, so a long GPU job is never cut off.
→ `scripts/llm/llm-reboot`, `GPU-VM.md` → *Reboots*

### Data

**MinIO** `RELEASE.2025-09-07T16-13-09Z` — S3-compatible object storage. Holds
guide media in `sunfire-guide-media` and, separately, the Postgres backups. The
Worker authenticates with a scoped service account that deliberately lacks
`s3:ListBucket`.
→ `kubernetes/apps/sunfire/minio/`

**CloudNativePG** `v1.31.0` operator, running PostgreSQL **16.15** as a
single-instance `Cluster`. One instance, not three — three replicas on one
hypervisor is theatre.
→ `kubernetes/apps/cnpg-system/`, `kubernetes/apps/sunfire/postgres-cnpg/`

**plugin-barman-cloud** `v0.16.0` — the CNPG backup plugin (separate from the
operator since barman moved out of `spec.backup`). Archives WAL continuously and
takes a daily base backup into MinIO. Proven by a restore drill, not by the
backups reporting success.
→ `kubernetes/apps/cnpg-system/plugin-barman-cloud/`

**offsite-backup** — restic `0.20.0` in a CronJob: a monthly, encrypted copy of
the `sunfire` database (`pg_dump`) and every guide image to **Backblaze B2**. It
checks every 6 hours and only runs once the newest snapshot is 30+ days old, so
a powered-off cluster delays a month rather than skipping it. Restore-tested,
not assumed. The restic password is in LastPass as well as SOPS.
→ `kubernetes/apps/sunfire/offsite-backup/`, [`runbooks/OFFSITE-RESTORE.md`](runbooks/OFFSITE-RESTORE.md)

**PostgREST** `v16.8` — turns the database into a REST API so the Worker needs no
Postgres driver. Reads `postgres-cnpg-rw`. Authenticates callers with a JWT whose
signing key is the one secret shared with Cloudflare.
→ `kubernetes/apps/sunfire/postgrest/`

**cert-manager** `v1.22.0` — present **only** because the barman plugin hard-requires
it for its internal mTLS. It issues nothing else; there is no `ClusterIssuer`.
→ `kubernetes/apps/cert-manager/`

### Networking

**cloudflared** `2026.12.2` — an outbound-only tunnel to the Cloudflare edge. It is
**locally managed**: the ingress map is a ConfigMap in this repo, not a dashboard
setting.
→ `kubernetes/apps/sunfire/cloudflared/`

**Traefik** `3.6.13` and **klipper-lb** — k3s' bundled ingress controller and
service LoadBalancer. Traefik serves Grafana on the LAN; Home Assistant takes a
klipper LoadBalancer on `:8123` directly. Any future LAN-only UI goes here rather
than on the tunnel.
→ ships with k3s, not managed here

**OpenTofu** `1.13.12` — declares the two Cloudflare DNS records and all six
Proxmox guests. Runs **by hand from the dev VM, never from inside the cluster** —
a reconciler that can delete the VMs it runs on is the failure mode this whole
layer split exists to avoid.
→ `tofu/`

### Observability

**kube-prometheus-stack** chart `96.9.1` — Prometheus `v3.17.0`, Alertmanager
`v0.35.1`, Grafana `13.4.0`, node-exporter and kube-state-metrics. About 30
scrape targets and 250 rules, two thirds of them alerting. Alerts fire and are visible; nothing is pushed anywhere,
deliberately.
→ `kubernetes/apps/observability/kube-prometheus-stack/`

**flux-monitoring** — PodMonitors for the Flux controllers and the operator, three
Flux alert rules, and Flux's own Grafana dashboards committed as JSON.
→ `kubernetes/apps/observability/flux-monitoring/`

**llm-vm** — a `ScrapeConfig` for VM 105's node-exporter, carrying its
llama.cpp and whisper.cpp metrics collectors, its dashboard, and alerts on GPU
temperature and the VM being unreachable. The guest is outside the cluster;
only the scraping lives here.
→ `kubernetes/apps/observability/llm-vm/`

**dev-vm** — a `ScrapeConfig` for the dev VM's node-exporter, an alert on it
being unreachable, and `NodeRootDiskLow`: any node-exporter target's root disk
under 20% free for 15 minutes. The exporter runs on the guest, installed by
hand; only the scraping lives here.
→ `kubernetes/apps/observability/dev-vm/`

**host-monitoring** — `ScrapeConfig`s for the Proxmox host's node-exporter and
smartctl_exporter, alerts on pools, scrubs, sanoid snapshots, the `local-lvm`
thin pool and drive SMART, and a dashboard. The exporters and the script
behind the pool metrics run on the host, installed by hand; only the scraping
lives here ([`HOST-MONITORING.md`](HOST-MONITORING.md)).
→ `kubernetes/apps/observability/host-monitoring/`

> **Reaching Grafana.** No hostname, no DNS: browse `http://192.168.50.104` directly
> (any of the three node IPs works; Traefik's klipper LoadBalancer answers on all of them).
> The Ingress carries no `host` rule, so it matches on IP alone — see
> `kube-prometheus-stack`'s `helmrelease.yaml`. Remote reach works the same way, over the
> tailnet subnet route (→ *Network*, above). The admin password is in git, encrypted —
> read it with
> `sops --decrypt kubernetes/apps/observability/kube-prometheus-stack/app/grafana-admin.sops.yaml`.
> Deliberately **not** added to the cloudflared tunnel: that would put an admin UI on the
> public edge and grow the tunnel's blast radius for something only ever used from this LAN.


### Host-level — outside Kubernetes entirely

**sanoid** — ZFS snapshots on the Proxmox host: 24 hourly, 30 daily, 6 monthly
across `minio-data` and the PGDATA zvol. This is the second,
independent backup layer; barman covers the database logically, sanoid covers the
volumes underneath it. Rollback was drilled, not assumed. Both stay on this host;
the B2 copy above is the only off-site one.
→ [`SANOID.md`](SANOID.md), and host config on `.101`

**mise** — pins the entire toolchain (`kubectl`, `flux`, `helm`, `sops`, `age`,
`opentofu`, `infisical`, `esphome`, `ansible-core`) and binds `KUBECONFIG` and
`SOPS_AGE_KEY_FILE` so `sops` finds its key with no flags. `kubectl` stays on
the server's minor. Git hooks in `.githooks/` run `mise install` whenever a
pull or branch switch changes `mise.toml`.
→ `mise.toml`, `.githooks/`

### Layer split

Which tool owns what, and why Flux does not own everything:

| Layer | Tool | Why not Flux |
|---|---|---|
| PVE host config — ZFS, network, NFS exports, packages | Ansible / manual | No declarative API; Flux cannot reach it |
| Guest OS packages — unattended-upgrades policy (`tailscale-gateway`; the rest run Ubuntu's defaults) | Ansible, run by hand | The guests apply updates themselves; only the policy is pushed |
| k3s node settings — kubelet image-GC thresholds (`/etc/rancher/k3s/config.yaml` on the workers) | Manual | Per-node file; Flux cannot reach it |
| VM and LXC lifecycle | OpenTofu + `bpg/proxmox` | Must survive the cluster being down |
| k3s workloads | **Flux** | This is what Flux is for |

The reasoning, and the circular-dependency argument against closing that gap, is
under *Cross-cutting decisions* in `GITOPS.md`.

---

## Repository layout

```
bootstrap/flux/flux-instance.yaml   flux-operator FluxInstance — the one imperative step
kubernetes/flux/cluster/            root sync target; every app is reached from here
kubernetes/apps/
  ├── cert-manager/       cert-manager          (exists only for the barman plugin)
  ├── cnpg-system/
  │     ├── cloudnative-pg/       CNPG operator
  │     └── plugin-barman-cloud/  backup plugin (must share the operator's namespace)
  ├── infisical/          Infisical Operator
  ├── kured/              reboots k3s nodes after kernel updates, drained, one at a time
  ├── media/
  │     ├── storage/        NFS PVs + PVCs on sas-pool  (prune permanently disabled)
  │     └── jellyfin/       media server, LAN and tailnet, CPU transcoding
  ├── observability/
  │     ├── kube-prometheus-stack/  Prometheus, Alertmanager, Grafana, exporters
  │     ├── flux-monitoring/        PodMonitors, Flux alerts, Flux dashboards
  │     ├── llm-vm/                 ScrapeConfig, dashboard and alerts for VM 105
  │     ├── dev-vm/                 ScrapeConfig for VM 101, node root-disk alert
  │     └── host-monitoring/        ScrapeConfigs, dashboard and alerts for the Proxmox host
  ├── reloader/           restarts workloads when their Secrets change
  ├── search/
  │     └── searxng/        metasearch backend for the VM 105 LLM presets' `web_search` tool
  ├── transcribe/
  │     └── api/            FastAPI mp3-to-text tool, LAN only, calling VM 105
  ├── voice/
  │     ├── voice-db/       CNPG Cluster — Home Assistant's recorder
  │     └── home-assistant/ Deployment, Service, config PVC
  └── sunfire/            a workload namespace — one directory per workload
        ├── storage/       MinIO's NFS PV + PVC  (prune permanently disabled)
        ├── minio/         S3 object storage     → minio-api.sunosrs.cc
        ├── postgres/      legacy credential only
        ├── postgres-cnpg/ CNPG Cluster + ObjectStore + ScheduledBackup
        ├── postgrest/     REST over Postgres    → db.sunosrs.cc
        ├── offsite-backup/ monthly restic → Backblaze B2
        ├── infisical/     InfisicalSecret CR
        └── cloudflared/   tunnel; routing in configmap.yaml
.github/workflows/        renovate.yaml (dependency PRs), validate-manifests.yaml (kustomize build, helm template,
                          dependency-graph check), doc-history.yaml (warn-only docs check)
.github/scripts/          render-charts.py (renders every HelmRelease), depgraph.py (the dependsOn graph below),
                          version-drift.py (doc versions vs pins), doc-history-check.py (current-state rule)
.claude/                  Claude Code project settings and the homelab-docs skill (documentation conventions)
esphome/                  voice-satellite firmware, wake-word model, SOPS-encrypted Wi-Fi secrets
scripts/                  bootstrap scripts (tunnel, MinIO accounts, Infisical seed), the
                          host/guest units for the GPU and voice stacks (`gpu-rebar`, `llm/`, `voice/`),
                          the `llm` CLI's `web_search`/`fetch_url`/`ocr_url`/`run_python` tools (`llm/tools/`),
                          and `transcribe-remote.sh` (the off-LAN client for `kubernetes/apps/transcribe`)
tofu/                     proxmox/ guests + cloudflare/ DNS, two roots — applied by hand
ansible/                  PVE host config (sanoid) and the gateway's unattended-upgrades policy — applied by hand
runbooks/                 repeatable procedures, meant to be re-run (restore drill, snapshot verification)
archive/                  completed one-time runbooks and superseded designs — history, not live docs
BACKLOG.md                every open item across this repo, in one place
```

Each app is `ks.yaml` (a Flux `Kustomization`) plus `app/` (plain manifests).
Ordering is expressed with `dependsOn`:

<!-- depgraph:start -->
<!-- Generated by .github/scripts/depgraph.py --write README.md; edit the ks.yaml files, not this block. -->
```mermaid
flowchart LR
  subgraph ns_cert_manager["cert-manager"]
    cert_manager["cert-manager"]
  end
  subgraph ns_cnpg_system["cnpg-system"]
    cloudnative_pg["cloudnative-pg"]
    plugin_barman_cloud["plugin-barman-cloud"]
  end
  subgraph ns_infisical["infisical"]
    infisical_secrets_operator["infisical-secrets-operator"]
  end
  subgraph ns_kured["kured"]
    kured["kured"]
  end
  subgraph ns_media["media"]
    jellyfin["jellyfin"]
    media_storage["media-storage"]
  end
  subgraph ns_observability["observability"]
    dev_vm["dev-vm"]
    flux_monitoring["flux-monitoring"]
    host_monitoring["host-monitoring"]
    kube_prometheus_stack["kube-prometheus-stack"]
    llm_vm["llm-vm"]
  end
  subgraph ns_reloader["reloader"]
    reloader["reloader"]
  end
  subgraph ns_search["search"]
    searxng["searxng"]
  end
  subgraph ns_sunfire["sunfire"]
    sunfire_cloudflared["sunfire-cloudflared"]
    sunfire_infisical["sunfire-infisical"]
    sunfire_minio["sunfire-minio"]
    sunfire_offsite_backup["sunfire-offsite-backup"]
    sunfire_postgres["sunfire-postgres"]
    sunfire_postgres_cnpg["sunfire-postgres-cnpg"]
    sunfire_postgrest["sunfire-postgrest"]
    sunfire_storage["sunfire-storage"]
  end
  subgraph ns_transcribe["transcribe"]
    transcribe_api["transcribe-api"]
  end
  subgraph ns_voice["voice"]
    home_assistant["home-assistant"]
    voice_db["voice-db"]
  end
  kube_prometheus_stack --> dev_vm
  kube_prometheus_stack --> flux_monitoring
  voice_db --> home_assistant
  kube_prometheus_stack --> host_monitoring
  media_storage --> jellyfin
  kube_prometheus_stack --> kured
  kube_prometheus_stack --> llm_vm
  cert_manager --> plugin_barman_cloud
  cloudnative_pg --> plugin_barman_cloud
  sunfire_minio --> sunfire_cloudflared
  sunfire_postgrest --> sunfire_cloudflared
  infisical_secrets_operator --> sunfire_infisical
  sunfire_storage --> sunfire_minio
  sunfire_minio --> sunfire_offsite_backup
  sunfire_postgres_cnpg --> sunfire_offsite_backup
  sunfire_storage --> sunfire_postgres
  plugin_barman_cloud --> sunfire_postgres_cnpg
  sunfire_minio --> sunfire_postgres_cnpg
  sunfire_postgres --> sunfire_postgres_cnpg
  sunfire_postgres_cnpg --> sunfire_postgrest
  cloudnative_pg --> voice_db
```
<!-- depgraph:end -->

`reloader` and `kube-prometheus-stack` deliberately have **no** `dependsOn`
of their own, so a stuck sunfire or cnpg Kustomization can never hold back
restarts or monitoring. `flux-monitoring`, `llm-vm`, `dev-vm` and `host-monitoring` depend on the stack only because `PodMonitor`,
`PrometheusRule` and `ScrapeConfig` do not exist as kinds until its CRDs are
registered.

> The `sunfire-postgres` node is not a database. It holds only the
> `postgres-credentials` Secret, which `sunfire-postgres-cnpg` reads for its
> `externalClusters` reference. PostgREST depends on `sunfire-postgres-cnpg`,
> the database it actually connects to.

---

## Repository boundaries

Three trees on the dev VM, deliberately siblings and never nested:

| Path | What it is | Git |
|---|---|---|
| `~/homelab/` | **This repo.** Cluster desired state | `lambo-n/homelab` (**public**) |
| `~/sunfire/` | The consuming app, cloned **for model context only** | `Sunfire-Team/sunfire` |
| `~/archive/` | Decommissioned Sun Clan Bingo assets, read-only | untracked, `chmod 700` |

> `~/sunfire-backend/` — the pre-GitOps manifests and plaintext copies of every
> live secret — was **deleted 2026-09-04**, once every value in it had been
> hash-verified as recoverable from SOPS or Infisical. The two that were not
> recoverable were already dead: a token for the tunnel deleted at the cutover,
> and a `PGRST_DB_URI` naming the retired `postgres` Deployment. Git history is
> the rollback path now, and **there is no plaintext secret anywhere on this VM.**

**Do not `git init` in `/home/dev` itself** — it would swallow the `~/sunfire/`
clone, `~/.ssh` and `~/.claude.json`. Keeping them siblings also means the app repo
and the infra repo can be pushed independently.

`lambo-n` rather than the `Sunfire-Team` org, deliberately: the cluster is personal
infrastructure, and it should not gain or lose readers when an org's membership
changes.

> ⚠️ **This repo is public**, so every `*.sops.yaml` payload is world-readable
> ciphertext and `age.key` is the only thing protecting it. Two consequences:
> the key's handling rules below are load-bearing rather than tidy, and a secret
> committed in plaintext is compromised the moment it is pushed — not merely
> exposed to whoever has repo access.

**No plaintext secret may be committed to any of the three.** Only `*.sops.yaml`
may exist here; `.gitignore` refuses a bare `secret.yaml` outright so it cannot be
staged by accident.

---

## Everyday commands

Run everything from `~/homelab` — mise's tool pins and `[env]` bindings only apply
inside this directory.

```bash
mise install                              # first time, or: mise trust && mise install

flux get kustomizations                   # what is reconciling, and whether it is happy
flux reconcile source git flux-system     # fetch main now instead of waiting out the 1m poll
flux logs --level=error --all-namespaces  # what went wrong

sops kubernetes/apps/sunfire/postgres/app/secret.sops.yaml   # edit a secret in place
sops --decrypt <file>                                        # read one
sops --encrypt --filename-override <dest>.sops.yaml <src> > <dest>

cd tofu/cloudflare && tofu plan           # tofu/proxmox is a separate root: plan with -refresh=false
```

> The `--filename-override` flag is required when the source file lives outside
> this repo — SOPS matches `creation_rules` against the *input* path.

**`age.key` is backed up in LastPass** (a secure note — human login from any
device). It is deliberately *not* in Infisical: a machine credential used to fetch
it would die with the VM it is stored on, which is precisely the disaster being
insured against. Without this key every secret here is unreadable, and **it must
never be `cat`-ed**, including to display it for backup.

**The restic password is in LastPass too**, for the same reason: it is the only
key to the off-site B2 copy, and its SOPS copy is on the host that copy exists
to survive.

---

## Where the details live

| Document | Covers |
|---|---|
| [`GITOPS.md`](GITOPS.md) | **Flags, gotchas and config context, by tool.** Start here when something is odd |
| [`BACKLOG.md`](BACKLOG.md) | Every open item across this repo, in one place |
| [`HARDWARE.md`](HARDWARE.md) | The physical inventory — devices, controllers, capacity |
| [`GPU-VM.md`](GPU-VM.md) | VM 105's GPU passthrough and llama.cpp inference stack — current state |
| [`VOICE.md`](VOICE.md) | The voice assistant — satellite firmware, Home Assistant, speech services |
| [`SANOID.md`](SANOID.md) | ZFS snapshot policy — which datasets, on what schedule |
| [`SAS-STORAGE.md`](SAS-STORAGE.md) | `sas-pool` — architecture, snapshots, Samba access |
| [`HOST-MONITORING.md`](HOST-MONITORING.md) | SMART tests, scrubs and host metrics — what's live and what's still open |
| [`runbooks/`](runbooks/) | Repeatable procedures — the CNPG restore drill, the off-site (B2) restore drill, the snapshot rollback drill, Jellyfin's storage on `sas-pool` |
| [`archive/`](archive/) | Completed one-time runbooks and superseded designs, kept for history |
| `tofu/README.md` | The two OpenTofu roots (`cloudflare/`, `proxmox/`), their tokens, and the import procedure |
| `AGENTS.md` | Orientation for AI assistants working in this tree |

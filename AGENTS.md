# Orientation for AI assistants working in this repo

This repository is the **desired state of the k3s cluster** (`lambo-n/homelab`,
branch `main`). Flux reconciles it: a change committed and pushed to `main`
reaches the cluster on its own, and `prune: true` means removing a manifest from
git deletes the live object.

Read [`README.md`](README.md) first — hardware, platform, and what each piece of
software does. [`GITOPS.md`](GITOPS.md) is the per-tool reference for flags and
gotchas; [`BACKLOG.md`](BACKLOG.md) is every open item.

> ⚠️ **This repository is public, deliberately, and stays that way.** Anything
> committed here is world-readable, including the encrypted `*.sops.yaml`
> payloads and the whole topology (IPs, hostnames, ports, firewall rules,
> credential *locations*). `age.key` is the only thing
> standing between a reader and those values — see rule 5.

---

## Where you are

Work happens on the **dev VM** (`192.168.50.103`, VMID 101), with this repo
checked out at `~/homelab`. `/home/dev` is deliberately **not** a git
repository; do not `git init` there or nest repos inside one another — it would
swallow `~/sunfire/`, `~/.ssh` and `~/.claude.json`.

| Path | What it is |
|---|---|
| `~/homelab/` | **This repo.** Cluster desired state |
| `~/sunfire/` | The Sunfire app, cloned **for model context only** (`Sunfire-Team/sunfire`) — never built or deployed from here |
| `~/archive/` (`chmod 700`) | Decommissioned Sun Clan Bingo assets, read-only. `pgdumpall-2026-09-02.sql` holds SCRAM hashes for retired roles and is `chmod 600` |

`~/sunfire-backend/` does not exist: every value it held was hash-verified as
recoverable from SOPS or Infisical before it was removed. **There is no plaintext
secret anywhere on this VM**, and that is a property to preserve.

Run everything from `~/homelab` — mise's tool pins and `[env]` bindings only
apply inside this directory.

---

## What this repo deploys

One directory per app under `kubernetes/apps/`, each `ks.yaml` (a Flux
`Kustomization`) plus `app/`:

| Namespace | Holds |
|---|---|
| `sunfire` | MinIO, CloudNativePG, PostgREST, cloudflared — object storage and relational data behind a Cloudflare Worker |
| `voice` | Home Assistant and the `voice-db` CNPG cluster for the voice assistant ([`VOICE.md`](VOICE.md)) |
| `observability` | kube-prometheus-stack, flux-monitoring, the VM 105 and dev VM scrape configs ([`GPU-VM.md`](GPU-VM.md)) |
| `cnpg-system` | CloudNativePG operator + `plugin-barman-cloud` |
| `cert-manager` | present only for the barman plugin's mTLS |
| `infisical` | Infisical Operator |
| `reloader` | restarts workloads when their Secrets change |
| `kured` | reboots k3s nodes after unattended-upgrades installs a kernel, one at a time, 03:00–06:00 Pacific |
| `transcribe` | A personal mp3-to-text tool, LAN only, calling `wyoming-whisper` on VM 105 |
| `search` | SearXNG, the metasearch backend for the `web_search` tool the `llm` CLI on VM 105 calls ([`GPU-VM.md`](GPU-VM.md) → *Tool calling*) |
| `media` | Jellyfin, serving the library on `sas-pool` over NFS, CPU transcoding ([`SAS-STORAGE.md`](SAS-STORAGE.md) → *Jellyfin*) |

Adding a workload means a new directory, its own `ks.yaml`, and a row in
`README.md` → *What runs on it*.

Some of the platform is **outside Kubernetes** and reconciled by nobody: ZFS and
sanoid on the Proxmox host ([`SANOID.md`](SANOID.md),
[`SAS-STORAGE.md`](SAS-STORAGE.md)), the guests themselves ([`tofu/`](tofu/)),
and the inference stack on VM 105 ([`GPU-VM.md`](GPU-VM.md)). Those documents
*are* the record; do not assume a git change reaches any of them. The dev VM
reaches VM 105 with `ssh llm` (user `dev`, passwordless `sudo`), so a fix there
is possible, but it is not in git until you copy it into `scripts/` and update
the doc that describes it. `ssh tailscale-gateway` is root on CTID 100 with a
`restrict`ed key, for the Ansible play in [`ansible/`](ansible/); the k3s
nodes' `sudo` needs a password this VM doesn't hold. Every Ubuntu guest patches
itself (unattended-upgrades), and kured and `llm-reboot` do the reboots: see
`GITOPS.md` → *kured + unattended-upgrades*.

---

## Guidelines

1. **This repo is the only source of truth for cluster manifests.** Git history
   is the rollback path. Do not hand-apply an object that a Kustomization owns.
2. **Toolchain:** `kubectl`, `flux`, `helm`, `sops`, `age`, `opentofu` and
   `infisical` are pinned by [`mise.toml`](mise.toml) and are on `PATH` via mise
   (activated in `~/.bashrc`). Do not install these system-wide or use the old
   `kubectl` v1.30. `.githooks/` runs `mise install` when a pull or branch
   switch changes `mise.toml` (`git config core.hooksPath .githooks`, once per
   clone).
3. **`kubectl exec` works: use it** for inspection and cluster work, including
   `psql` in the CNPG pod and `mc` in the MinIO pod; the owner expects it. Two
   limits apply:
   - **The Proxmox host accepts one SSH key from the dev VM**,
     `id_ed25519_pve-hostconfig` (root, restricted to `.103` by `from=`),
     added for the Ansible host-config layer (`ansible/`, `SANOID.md`). It is
     unrestricted root once connected, but its purpose is that layer's own
     playbooks and read-only checks — `zfs`, `qm` and `pveum` administration
     stay the owner's to run by hand. The key existing doesn't make those
     commands something to automate ad hoc; give the owner the command
     instead.
   - **New credentials come from owner-run scripts** (`scripts/minio-*-account.sh`,
     `scripts/offsite-backup-secret.sh`), which generate them in the pod or at a
     silent prompt and pipe them straight into `sops`, so they never appear in
     assistant output. Exec does not change that. Likewise, list Secret *names*,
     never `.data`: a `custom-columns` listing once printed truncated secret
     values into the session transcript.
4. **Verification is behavioural, not status-based.** Several failures recorded
   in `GITOPS.md` reported success: a rotated Secret that never restarted its
   pod, an alert rule over a metric that does not exist, a backup nobody had
   restored. Check the thing itself.
5. **Secret security.** Never write a plaintext secret into this repo, into
   `~/sunfire/`, or into any git repository. Only SOPS-encrypted `*.sops.yaml`
   is permitted here; `.gitignore` refuses a bare `secret.yaml` outright. Edit
   one with `sops kubernetes/apps/<ns>/<app>/app/secret.sops.yaml`. The age
   private key at `age.key` is gitignored and must never be printed, committed
   or transmitted — **do not `cat` it, even if asked to display it for backup**;
   tell the user to run the command themselves. It is backed up in LastPass.
6. **Two secret systems, deliberately** (settled 2026-09-02 — see `GITOPS.md` →
   "SOPS + age" and "Infisical"):
   - **SOPS + age**, in this repo, for **cluster-only** secrets (MinIO root,
     `POSTGRES_PASSWORD`, `PGRST_DB_URI`, cloudflared tunnel credentials, the
     LLM API key, ESPHome Wi-Fi secrets, the off-site backup's B2 key and restic
     password, SearXNG's session key). Keeps cold boot self-contained — this
     cluster is frequently powered off.
   - **Infisical** as system of record for **cross-boundary** secrets that must
     stay byte-identical between the cluster and the Cloudflare Worker's
     `production`/`feature` environments: `PGRST_JWT_SECRET` and the four scoped
     MinIO Worker keys.

   Do not migrate cluster-only secrets to Infisical — that trades a
   self-contained boot for a cloud dependency and buys nothing. Do not add a new
   cross-boundary secret to SOPS only.
7. **Infrastructure credentials are not in either system.** The Proxmox and
   Cloudflare API tokens live in LastPass and are exported per shell; putting
   them behind a service that runs on the VMs they manage is a bootstrap loop.
   See [`tofu/README.md`](tofu/README.md) → *Where each credential lives*.
8. **Root docs describe the present; history goes in [`archive/`](archive/).**
   Every `*.md` at the repo root (`README.md`, `GITOPS.md`, `BACKLOG.md`,
   `GPU-VM.md`, …) says how the homelab *is*, as if it had always been that
   way. When something changes, rewrite the affected text to the new state —
   don't append to it. The story of the change goes in `archive/` (see
   [`archive/README.md`](archive/README.md)), and the root doc links to it in
   one line.
   - **Does not belong at the root:** "closed / corrected / fixed / found /
     verified *\<date\>*", "an earlier revision said…", "used to", "no longer", <!-- doc-history:allow -->
     "since *\<date\>*", how-it-was-found narratives, before/after test
     tables, strike-throughs or ✅ markers on finished work.
   - **Does belong:** the current config, why it is that way, the gotchas,
     and how to check it *now* (a repeatable test and its expected result).
   - **`BACKLOG.md`** holds open items only. When one is done, delete it
     (the history, if worth keeping, goes to `archive/`). Don't tick it.
   - **Enforced, loosely:** `.github/scripts/doc-history-check.py` flags
     history-style wording in added lines. It runs as a Claude Code
     PostToolUse hook (`.claude/settings.json`) and as a warn-only CI check.
     It is a heuristic, so read what it flags and use judgement. Existing
     violations get fixed when you touch the section anyway, not in drive-by
     sweeps.
   - **The full conventions** (what goes in which file, diagrams, version
     claims, checklists) are in
     [`.claude/skills/homelab-docs/SKILL.md`](.claude/skills/homelab-docs/SKILL.md).
     Claude Code loads it as a skill; other agents should read it before
     editing docs.
9. **A new local model isn't done when it's downloaded.** Adding, renaming,
   resizing or removing a model on VM 105 means every step in
   [`runbooks/ADD-LOCAL-MODEL.md`](runbooks/ADD-LOCAL-MODEL.md), in the same
   change: the router preset (beside `fast` and whisper, or alone with an
   `llm-mode`), Hermes, the `llm` CLI, aider, Grafana and `GPU-VM.md`; or, for
   an image, music or speech model, its own service and its needrestart
   exemption. Do it without being asked. `.github/scripts/llm-preset-check.py`
   catches most of what's missed.
10. **Hermes changes go on the `hermes` branch.** It is long-lived: commit
   anything under `scripts/llm/hermes/`, and the docs that go with it, there
   instead of on `main` or a new feature branch. Open its PR to `main` only
   when the owner asks, and merge with a merge commit, never squash or rebase,
   which would make the next PR repeat the old commits. Afterwards bring
   `main` back in with `git merge origin/main`. The `hermes-keep-branch`
   ruleset on GitHub blocks deleting it. Everything else still branches from
   `main`.

---

## Working on the Sunfire workload

`sunfire` is the namespace backing [`sunosrs.cc`](https://sunosrs.cc)'s
Cloudflare Worker. A few facts that are easy to get wrong:

- **Schemas and IAM policy live in the app repo**, not here:
  `~/sunfire/homelab/postgres/` (DDL and grants) and
  `~/sunfire/homelab/minio/policy.json`. Update them there rather than writing
  ad-hoc SQL. `~/sunfire/homelab/RUNBOOK.md` has the procedures.
- **Unified media store**: production, feature and local dev all
  use the one `sunfire-guide-media` bucket and the `public` schema. There is no
  `-feature` bucket and no `sunfire_feature` schema. Two MinIO service accounts
  remain — same policy, same bucket — only so a feature/local key can be revoked
  independently of production.
- **MinIO pod gotchas:** `kubectl cp` fails (no `tar` in the image — pipe via
  `cat` on stdin), and the image lacks `sed`/`grep`/`awk`. `mc ls` / `mc stat`
  **cannot** verify the scoped policy, because it deliberately withholds
  `s3:ListBucket`. Verify with put/get/delete.
- **The app is never built or deployed from this VM.** Cloudflare Workers Builds
  does that on a push to `main` in the app repo.
- **Wrangler**, if Worker secrets need inspecting: `source ~/.nvm/nvm.sh` first,
  then `npx wrangler secret list [--env feature]` from `~/sunfire`. Worker
  secrets are **write-only** — `list` returns names, never values.

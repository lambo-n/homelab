# Improvements

Proposals from a read-only audit of the whole homelab, ranked by value for one
person at home. Measurements are from 2026-12-24 unless an item says otherwise;
Prometheus keeps about 15 days, so "two weeks" is as far back as most of them go.

These are proposals, not commitments. When one is accepted, move it to
[`BACKLOG.md`](BACKLOG.md); when it is done or turned down, delete it here.
**B** marks an item that is already in the backlog and has new evidence.

Effort: **S** under an hour or two, **M** an evening, **L** a project.

## The picture

- **Local agents are the main workload.** VM 105 is in agent mode about 95% of
  the time. Almost everything it generates comes from one preset,
  `uncensored-4-agent`.
- **That mode turns off speech-to-text** and the `fast` model, so the voice
  assistant and `transcribe` can't work most of the time.
- **The homelab is effectively always on**, about 99.8% up. Some decisions
  assume it is often powered off, above all sending alerts nowhere.
- **Capacity is not the problem.** The k3s workers have 128 GiB of RAM each and
  peak under 4 GiB. What is short is VRAM, the single model slot, and
  `k3s-worker1`'s 30 GiB root disk.
- **Failures here are quiet.** The off-site backup, the voice satellite and
  the node disk all have problems that nothing reported.

## Ranked list

| # | Item | Effort | Who |
|---|---|---|---|
| 1 | Save a copy of MinIO's image **B** | S | owner (node `sudo`) |
| 2 | Clear the off-site backup's stale lock and stop it hiding failures **B** | S | both |
| 3 | Back up the guests, Home Assistant, Jellyfin and the host config | M | both |
| 4 | Send important alerts to a phone or inbox | S–M | both |
| 5 | Grow `k3s-worker1`'s root disk | S | owner |
| 6 | Give k3s and Flux an update path | M | both |
| 7 | Run speech-to-text on the CPU | S–M | assistant |
| 8 | Get the voice satellite back online | S | owner |
| 9 | Copy the PC backups off the host | M | both |
| 10 | Save the unsaved patches from VM 105 **B** | S | assistant |
| 11 | Stop stray model loads and heavy compactions | S | both |
| 12 | Fix the images Renovate can't update | S | assistant |
| 13 | Add the missing health checks and alerts | S | assistant |
| 14 | Pin what `transcribe-api` installs, or retire it | S | assistant |
| 15 | Let VM 105 reboot when an agent mode is idle | S | assistant |
| 16 | Give Jellyfin the CPU features it needs | S | both |
| 17 | Wait three days before merging image and chart updates | S | assistant |
| 18 | Clean up the git checkout | S | both |
| 19 | Smaller items | S | either |

**Order matters in two places:** do 1 before 5, 6 or 16, because all three
restart nodes. Do 7 before 8, so voice has speech-to-text when it is back.

### 1. Save a copy of MinIO's image (B)

- **Evidence:** quay.io returns 401 for `minio/minio`. The only known copy is
  on `k3s-worker1`, which is 69% full with image cleanup set to start at 65%.
  Kubelet has logged `FreeDiskSpaceFailed` 816 times.
- **Risk:** the running container protects the image. If the pod is removed or
  slow to start, cleanup could delete it. That would stop the clan site's media
  and the local Postgres backups. This is inferred from how kubelet works; it
  hasn't happened.
- **Do:** export the image to a tarball in
  `/var/lib/rancher/k3s/agent/images/`, which k3s imports at start. Confirm the
  pinned digest survives the export before relying on it, and keep a second
  copy off the node.
- **Then:** move to a registry the owner controls or a maintained fork.

### 2. Off-site backup: clear the lock, stop hiding failures (B)

- **Evidence:** the monthly run on 2026-12-24 saved its snapshot, then exited:
  `repository is already locked by PID 7 on offsite-ls`, a lock created
  2026-09-21. The retry saw a new snapshot, said "not due", and the Job
  reported Complete.
- **Effect:** data does reach B2. `forget --prune` and `restic check` did not
  run, and probably haven't on any run while that lock existed (inferred).
- **Do:** the owner runs `restic unlock` once. In `cronjob.yaml`, run
  `restic unlock` (it removes only stale locks) before `forget`, and run
  `forget` and `check` even when no new snapshot is due.
- **`DeadlineExceeded`:** the lock fails in seconds, so it doesn't explain that
  backlog item. The two failures on 2026-12-09 were an image pull error.

### 3. Back up what lives on only one disk

- **Evidence:** Proxmox has no `vzdump` jobs and no dumps. Sanoid doesn't cover
  the guests' root disks.

| Data | Where | Snapshots | Copy elsewhere |
|---|---|---|---|
| Sunfire database, guide media | `archive-pool` | yes | B2, monthly |
| Voice history (`voice-db`) | `archive-pool` | yes | none, deliberately |
| Home Assistant config | `k3s-worker1` root disk | **no** | **none** |
| Jellyfin users and watch history | `k3s-worker1` root disk | **no** | **none** |
| Dev VM, OpenTofu state | root disk | **no** | **none** |
| Proxmox host config | boot mirror | **no** | partly in docs |
| PC backups (246 GiB) | `sas-pool` | yes | only the PCs themselves |
| Jellyfin library | `sas-pool` | 7 days | none |
| Generated images and music, custom GGUFs | `llm-pool` | **no** | **none** |
| VM 105 setup | root disk | no | mostly `scripts/` |
| `age.key` | dev VM | no | LastPass |

- **Do:** a weekly `vzdump` of guests 100–105 to a new dataset on `sas-pool`,
  keeping two or three, plus a tar of the host's `/etc` and `/etc/pve`. Keep it
  outside `sas-pool/data`, which Samba shares. Copy VM 105's generated files
  and custom GGUFs (about 25 GB) there too. Test one restore.
- **Fix with it:** `tofu/README.md` and `GITOPS.md` say OpenTofu state is
  "backed up with this VM". The VM has no backup.

### 4. Send important alerts somewhere

- **Evidence:** Alertmanager's only receiver is `null`. `GITOPS.md` says to add
  one the day the cluster is expected to stay up, and it does stay up. Items 2,
  5 and 8 all went unreported.
- **Noise so far:** in two weeks only failed Jobs and one 12-minute burst of
  Flux failures would have notified. Rebooting all three nodes would not have.
- **Do:** one receiver (ntfy, email or Discord) for `warning` and `critical`.
  Optionally, send `Watchdog` to a free external heartbeat with an hour's
  grace, so a dead host is noticed too.

### 5. Grow `k3s-worker1`'s root disk

- **Evidence:** 31% free. Every image on the node is in use, so cleanup frees
  nothing and stays armed. The backlog's data-disk item waits for 25% free, but
  the trouble has already started.
- **Do:** add 16 GiB with the steps in
  [`runbooks/DISK-SPACE.md`](runbooks/DISK-SPACE.md); the thin pool has room.
  Leave the separate data disk for Loki or longer metric retention.

### 6. Give k3s and Flux an update path

- **k3s:** all nodes run v1.35.5 and 1.35.12 is out. 1.35 reaches end of life
  on 2027-02-28. Renovate updates only the `kubectl` client. Write a runbook
  (copy the datastore first, then control plane, then workers), go to the
  latest 1.35, then 1.36. Have Renovate open a PR as the reminder.
- **Flux:** flux-operator is 0.59.0, and `bootstrap/` is outside the path Flux
  syncs, so edits to `flux-instance.yaml` never apply. Bring the operator and
  the instance into the synced path and pin the version. Re-test the Flux
  alerts afterwards, because they use the operator's metrics.

### 7. Run speech-to-text on the CPU

- **Evidence:** whisper was up 4% of the last two weeks. VM 105 has CPU and RAM
  to spare, and `VOICE.md` records CPU whisper at 1.84 s for 11 s of audio.
- **Do:** keep a CPU-only `whisper-server` running in agent modes. Test it
  during an agent run to see whether they slow each other down.
- **Also:** when whisper is down, `transcribe` appears to return empty text as
  a success (read from the code, not tested). Return an error instead.
- **Limit:** voice also needs a language model, and `fast` is off in the same
  modes. This item alone fixes transcription, not voice.

### 8. Get the voice satellite back online

The voice assistant stays, with light use.

- **Evidence:** the satellite's last sensor data is from 2026-10-15. It is
  `unavailable` in Home Assistant and doesn't answer a ping. `VOICE.md` says it
  works end to end.
- **Do:** power-cycle or reflash it. Then add an alert for when it has been
  unavailable for a day, so the next outage is noticed.
- **To make it worth using:** do item 7, find a home for a small language model
  outside the agent modes, and expose something useful to it, such as the
  weather and the to-do list.

### 9. Copy the PC backups off the host

- **Evidence:** 246 GiB in `sas-pool/data/linux-backups` holds backups of three
  computers, on one RAIDZ1 of same-batch 2018 drives. `HARDWARE.md` says not to
  keep the only copy of anything there.
- **What matters:** a backup of a PC that still holds the files is already a
  second copy. A backup of a wiped or retired PC may be the only one.
- **Do:** put whatever exists only here into a second restic repository on B2.
  All of it would cost roughly $1.60 a month at an assumed $6 per TB-month.
- **Also:** the older backups are not refreshed. Delete any that a newer one
  covers, after checking.

### 10. Save the unsaved patches from VM 105 (B)

- **Evidence:** the FLUX.2 fix is an uncommitted change to `cpy.cpp` in
  `/models/src/sdcpp-i64`, on a disk with no redundancy or snapshots. The
  `wyoming-whisper` handler patch is in the same position.
- **Do:** save both diffs under `scripts/` now. Finishing FLUX.2 can wait,
  because no image has been generated in December.
- **Later:** one ordered runbook for rebuilding VM 105. The steps are spread
  across `GPU-VM.md` and `archive/`.

### 11. Stop stray model loads and heavy compactions

- **Stray loads:** on 2026-12-21 and 2026-12-24 a single request loaded
  `qwen4-35b-agent` and evicted the working model and its prompt cache.
  Rebuilding after the second took about 10 minutes, plus the swap. The likely
  cause is a Hermes side task using the default profile. Check `agent.log` on
  the machine running Hermes, then pin that task to the live model.
- **Compaction:** since the Hermes v1.0.8 update, sessions keep about 122k
  tokens after compacting, up from about 61k. `min_tail_user_messages: 3` looks
  like the reason. Try `1`, and watch whether the agent loses its thread.

### 12. Fix the images Renovate can't update

- **Postgres (both clusters):** pinned at 16.15 with no update PRs, although
  `GITOPS.md` calls it Renovate-tracked. Enable the preset's CNPG rule and move
  to CNPG's suffixed tags. Keep the merge manual.
- **SearXNG:** still on a September build. Brave and Wikidata fail every
  request and DuckDuckGo most of them, so agent web search leans on about one
  engine. Update it, enable the preset's rule (it expects the `ghcr.io` image),
  and swap out the dead engines. A newer build may not cure the blocking.
- **Jellyfin:** current today, but its tag has the same shape and may get stuck.

### 13. Add the missing health checks and alerts

- **`cloudflared` and `postgrest` have no probes**, so a hung one looks healthy
  and a bad automatic update isn't caught. Use `/ready` on `cloudflared`'s
  `:2000`, and PostgREST's admin port.
- **Postgres backups have no metrics.** Scrape `postgres-cnpg` on port 9187 and
  alert when
  `barman_cloud_cloudnative_pg_io_last_available_backup_timestamp` is older
  than 36 hours. The similar `cnpg_collector_…` metric always reads 0 here.
- **Failed systemd units never alert.** The chart's rule selects a job that has
  no systemd series. Write one for `pve`, `llm` and `dev`, leaving out
  `openipmi`, which always fails.
- **The dev VM needs a reboot**, and nothing tracks that. Add an alert after 14
  days and keep the reboot manual.

### 14. Pin what `transcribe-api` installs, or retire it

- **Evidence:** every start runs `apt-get` and `pip install` as root with no
  versions. It needs the internet to boot and takes whatever is newest. It had
  no requests in the last pod's lifetime.
- **Do:** pin versions with hashes, or build a small image. If *Lecture to
  notes* below goes ahead, fold it into that instead.

### 15. Let VM 105 reboot when an agent mode is idle

- **Evidence:** automatic reboots need normal mode, which held 4% of the last
  two weeks. A reboot is pending now.
- **Do:** also allow a solo agent mode that has been idle for two or three
  hours inside the window, then restore the mode. A reboot empties the prompt
  cache, so the next session starts slowly.

### 16. Give Jellyfin the CPU features it needs

- **Evidence:** `k3s-worker1`'s virtual CPU hides AVX and AVX2, which software
  transcoding uses heavily. `GITOPS.md` says browsers transcode most of the
  library.
- **Do:** set the VM's CPU type to `host` and give it 8 cores; it needs a full
  stop and start. The speedup is expected, not measured.
- **Also:** turn on transcode throttling and segment deletion in Jellyfin's
  settings. Both are off, so a few minutes of viewing converts the whole file.

### 17. Wait three days before merging image and chart updates

- **Evidence:** tools and GitHub Actions wait three days in case a release is
  bad or compromised. Images and charts don't, and most merge within minutes.
- **Do:** set `minimumReleaseAge: 3 days` for them too, and move
  kube-prometheus-stack, the noisiest at about 60 PRs, to a weekly schedule.

### 18. Clean up the git checkout

There are no extra worktrees or stashes. What is left over, all ignored by git:

- 11 OpenTofu state backups, a `pre-split` copy, `tofu/vm105.tfplan` and a
  root-level `tofu/terraform.tfstate`. Confirm the `cloudflare` and `proxmox`
  states are current first. State can hold sensitive values and has no backup.
- Three `.aider*` items, five `__pycache__` folders and an empty
  `.claude/worktrees/`.

> ⚠️ **Don't use `git clean -x` or `-X` here.** It would also delete `age.key`,
> `kubeconfig`, `ssh-config` and the live OpenTofu state.

### 19. Smaller items

- **Worker RAM:** cut both workers from 128 to 32 GiB, then raise ZFS's cache
  limit from 12.5 to about 64 GiB. Little gain on its own, so do it during
  another restart.
- **Metrics:** about 10,900 series (14%) feed no rule or dashboard.
- **Infisical:** it delivers one key to the cluster, at the cost of an operator
  and a cloud dependency. Moving that key to SOPS reopens a settled decision.
- **Network policy:** none outside `flux-system`. Egress rules for `sunfire`
  and `search` are the only ones worth the trouble.
- **Tailnet policy:** add a `tests` block that denies k3s `:6443`.
- **Clan site path:** traffic is low by nature, but the tunnel has carried 0
  requests in the 5.6 days since its pod started. Load one guide image and see
  whether `cloudflared_tunnel_total_requests` moves. If it doesn't, either the
  Worker serves it from cache or the path is broken.
- **Boot mirror health (B):** iDRAC can email about disks, power supplies and
  fans, which would replace the manual check.
- **VM 105 leftovers:** about 107 GB of unused models and wake-word training
  data. There is no hurry with 1.1 TB free. Keep the training data, which is
  needed to retrain the wake word.

## New uses, best fit first

1. **Lecture to notes (M).** Drop audio into a shared folder; whisper writes a
   transcript and the loaded model writes notes beside it. It joins pieces that
   already exist, and replaces the `curl` step that may be why `transcribe`
   goes unused. Needs item 7. A 75-minute lecture should take about 13 minutes
   on the CPU (extrapolated).
2. **Ask questions about those notes (S, after 1).** Point Hermes at the notes
   folder. Its context is large enough to hold a course, so no document
   database is needed.
3. **Photo backup with Immich (M–L).** It fits: 6–8 GB of RAM, and `sas-pool`
   has terabytes free. Its database must be on local disk. Do item 9 first, and
   only if photo backup is wanted.
4. **A web chat page such as Open WebUI (S–M).** Useful for chatting while the
   PC is off, but the Hermes phone app covers most of that. It would compete
   with agent runs for the one model slot.
5. **Queued GPU jobs (M).** Agent runs happen at unpredictable hours, so this
   needs a queue that waits for an idle card, not a nightly slot. Build it once
   there is a real job for it.

**Not worth it now:** AI image features for the clan site (few uploads, and the
FLUX.2-dev licence is non-commercial), a file-sync server (Samba covers it), a
document database for AI search (nothing to index yet), another coding agent, a
dashboard, and Jellyfin on the B70 (already ruled out in `GITOPS.md`).

## Questions for the owner

- **Which PC backups are the only copy?** (item 9)
- **Where should alerts go?** (item 4)

## Doc fixes to make along the way

- "Frequently powered off" appears in `GITOPS.md`, `HOST-MONITORING.md` and
  several manifest comments. Keep the cold-start rule and drop the claim.
- `README.md` lists `~/sunfire/` as cloned on the dev VM. It isn't there.
- `VOICE.md` says the voice assistant works end to end.
- `GITOPS.md` says nothing reads Infisical's key yet. PostgREST does.
- `BACKLOG.md` and `GITOPS.md` give old free-space figures for `k3s-worker1`.
- `homelab-docs/SKILL.md` tells editors to update a namespace table in
  `AGENTS.md`. That table lives only in `README.md`.
- `README.md` → *Where the details live* needs a row for this file.

## Checked and fine

- All Flux objects are Ready, no scrape target is down, and there are no
  out-of-memory kills or pending pods.
- All three ZFS pools are online with clean scrubs, and no drive is hot.
- Daily Postgres backups complete, and a restore from B2 has been tested.
- Both public hostnames refuse anonymous requests.
- The prompt cache is reused about 98% of the time, and unloading an idle model
  would save almost no power.
- Average draw is 258 W, about $450 a year at an assumed $0.20 per kWh. The
  CPU already spends most of its time asleep, so there is no easy saving.
- Three nodes on one host add no real redundancy, but rebuilding isn't worth it
  for its own sake. If Talos happens, use one or two nodes with bigger disks.

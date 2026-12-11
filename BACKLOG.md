# Backlog

Every open item across this repo, in one place, so nothing is tracked only in
a runbook nobody re-reads. Each entry says what it's waiting on and where the
fuller context lives. Nothing here is blocking day-to-day operation.

## GPU / LLM VM

- [ ] **Finish and install the int64 `sd-server` build (FLUX.2 edit crash).**
      Large FLUX.2 requests crash the card (`UR_RESULT_ERROR_DEVICE_LOST`) or
      silently corrupt the image. The copy kernels in
      `ggml/src/ggml-sycl/cpy.cpp` take strides and offsets as 32-bit `int`,
      and FLUX.2's fused single-block tensor (221,184 B row stride) overflows
      them once the sequence passes **9,709 tokens**: 512 text + W·H/256 +
      each reference at up to min(1 MiP, W·H)/256. Two refs at 1024², or
      text-only at 1792², are enough. The patched build (offsets → `int64_t`)
      is in `/models/src/sdcpp-i64/build-sycl` and passes 2 refs at 1024²;
      `sd-server.service` still runs `/models/src/stable-diffusion.cpp/build-sycl`.
      Left to test: text-only 1792², segmented 1680², 3–4 refs at 1024²,
      identical output to the old build below 9,709 tokens, and one real
      2-photo edit at full steps. Then point the service at the new build,
      add the build steps to `scripts/llm/` and a ⚠️ to
      [`GPU-VM.md`](GPU-VM.md) → *Image generation*, and consider an upstream
      llama.cpp PR (the bug is still in `master`).

- [ ] **Check back on Intel (SYCL) support for Qwen 4.** The Qwen 4 presets
      run on llama.cpp `1.1.1-dev` build 2223 with three SYCL gaps
      ([`GPU-VM.md`](GPU-VM.md) → `qwen4-35b`, `uncensored-4`). Every month or
      two, look at upstream `ggml/src/ggml-sycl/` for:
      - **A kernel for sparse attention over K/V rows.** Without it the router
        logs `Flash Attention over K/V rows not supported, set to disabled` and
        reads every cached token, so long-context speed falls as the window
        fills. Gone from the log on a new build means it landed.
      - **A type check in `supports_op` for `CONV_2D_DW`.** With it, the
        upstream `uncensored-4` GGUF (BF16 `ple_conv1d`) falls back to the CPU
        instead of aborting, and the patched `…-F16conv-…` copy can go. Not
        reported upstream yet.
      - **`FLASH_ATTN_EXT` NaNs** in `test-backend-ops` (4 cases, head size
        128, f16 KV, fully masked rows). Our presets use q8_0 KV, so they
        shouldn't hit it, but one Qwen 4 long-prompt answer in 22 came back
        as garbage with no error ([`GPU-VM.md`](GPU-VM.md) → ⚠️ under
        `qwen4-35b`). If it recurs, save the request and the router log, and
        re-run that request on its own to see whether it reproduces.

      Also watch for **Qwen4-27B** (announced, no release date). Each new
      build goes through [`runbooks/ADD-LOCAL-MODEL.md`](runbooks/ADD-LOCAL-MODEL.md)
      → 1b before it goes live, and after one that changes the SYCL attention
      path, re-measure MTP: it doesn't pay on Qwen 4 today.
- [ ] **Keep Hermes' goal judge on the session's preset.** After a
      goal-supervisor `continue` on an `uncensored-4-agent` run, a
      ~1,000-token request asked for `qwen3.8-27b-agent` (`config.yaml` →
      `model.default`). That unloads the worker's model and its prompt cache
      with it, and the worker re-reads its history: 290 s and 505 s on
      2026-12-11 (13:26Z, 14:15Z). Probably Hermes' `goal_judge` falling back
      to `model.default` instead of the `-m` preset. Confirm with a `/goal`
      run on a non-default preset while watching
      `journalctl -u llama-router | grep "loading model"`, then fix it in
      Hermes' config or the plugin. Context: [`GPU-VM.md`](GPU-VM.md) →
      *Prompt cache*, *goal-supervisor on the default profile*.

- [ ] **Rotate router API key 1** (line 1 of `/etc/llama/api-keys` on VM
      105) and update the clients that use it. It was printed into a session
      transcript. See [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#b70-fan-and-coil-whine-sweep-2026-11-21).
- [ ] **Direct fan control for the B70, once it's practical.** Stock `xe` has
      none. Intel's `drm/xe/hwmon` fan-control series (patchwork 168027) adds
      `pwm1` and a fan curve but isn't in a released kernel. It also unblocks
      `xpu-smi --fancurve`. `exzile/intel-arc-pro-fan-control` builds it
      out of tree today: kernel 7.0 (VM 105's), confirmed on the B60, one
      B70 report, rebuild per kernel update. Waiting on the series to merge,
      or a decision to run the out-of-tree build. Low priority: the B70's fan
      isn't a noise problem; the host's PSU fans are (*Host* below).

## Windows 11 VM (106)

- [ ] **Import `win11` into OpenTofu** with `prevent_destroy`, by the same
      generate-from-live sequence as the other imported guests. Needs the
      owner's `!import` token. See [`tofu/README.md`](tofu/README.md).

## Voice assistant — leftovers

**Working end to end.** The satellite is flashed, adopted at `192.168.50.70`, and answering on the
custom "Hey Doofus" wake word; the items below are what is left. See [`VOICE.md`](VOICE.md).

- [ ] **Judge the wake word at `probability_cutoff: 0.93`** after a few days
      of real use. It runs at 0.93 because 0.97 gave zero false wakes but often
      missed the correct phrase. If false wakes appear, go back to 0.95. If misses
      persist, retrain with the owner's own recordings as positives rather than
      dropping far below 0.90. See [`VOICE.md`](VOICE.md) → *Wiring it in*.
- [ ] **Re-enable Home Assistant device control (Assist)** for the
      conversation agent once real entities exist — off today because the 4B
      model burns through HA's tool-iteration cap calling `GetLiveContext`
      with nothing exposed yet.
- [ ] **Track the `wyoming-whisper` patch and alert on STT failures.** The
      bridge (`/opt/wyoming/whisper-api/wyoming_whisper_api_client/handler.py`
      on VM 105) is patched in place to return an empty transcript when
      `whisper-proxy` answers non-200, instead of dying; the patch is not in
      this repo and a reinstall of the package would drop it. Copy the
      handler under `scripts/voice/` and deploy it from there, and alert on
      non-200 from the proxy so a silent satellite shows up in Grafana.
- [ ] **V5, deferred** — an LVGL status display, a CPU-only STT fallback for
      when VM 105 is off, and Prometheus metrics on the pipeline. Each measured
      against the V3e heap baseline.

## Sunfire

- [ ] **Move MinIO off `quay.io/minio/minio`.** MinIO's quay.io repos return
      401 to anonymous pulls, the server image included. The pod runs only
      because `k3s-worker1` has `RELEASE.2025-09-07T16-13-09Z` cached and the
      Deployment is pinned there (`sunfire/role: minio`). A node rebuild or an
      image prune leaves MinIO unable to start, and with it the Worker's media
      and the barman backups. Options: copy the cached image into a registry
      we control (`ctr -n k8s.io images export` on worker1 needs the node's
      `sudo`), or move to a maintained build or fork. Check (401 while the
      problem stands, 200 if the repo is public again):

      ```bash
      curl -so /dev/null -w '%{http_code}\n' \
        https://quay.io/api/v1/repository/minio/minio
      ```

## Backups

- [ ] **Find why `offsite-backup` runs hit `activeDeadlineSeconds` (1800).**
      Three Jobs failed `DeadlineExceeded`: 2026-10-24 06:23 and 12:23 (the
      due run; 18:23 then succeeded) and 2026-11-02 00:23 (a not-due run that
      only lists snapshots). Nodes were up both times. Pod logs were already
      gone, so catch the next failure live:
      `kubectl -n sunfire logs job/<name> --all-containers`. Suspect B2
      latency or a stuck restic lock. Check that `KubeJobFailed` reaches
      someone. See [`runbooks/OFFSITE-RESTORE.md`](runbooks/OFFSITE-RESTORE.md).

## Host

- [ ] **Finish checking the quieter PSU fans under long load.** Hold
      steady inference load for 30+ minutes at 275 W and at 160 W, watching
      the hardware log for PSU faults and noting when the fans come on. Their
      lower power suggests less airflow, and the runs so far lasted 5 and 7
      minutes. Then decide whether Hot Spare goes back off. See
      [`HARDWARE.md`](HARDWARE.md#power-supplies-and-the-psu-fan-noise).

## Hardware — still unknown

From [`HARDWARE.md`](HARDWARE.md) → "Still unknown":

- [ ] BOSS-S2 boot mirror health — invisible to every monitor in this repo
      (verified: no Prometheus series exists for `sda` past its own pass/fail
      bit — see `HARDWARE.md` → *SATA SMART baseline*). A failed M.2 surfaces
      only in iDRAC or the BOSS CLI, neither reachable from the dev VM — the
      owner's to check.
- [ ] Total front-bay count and how many are physically empty — decides whether
      expansion needs a new chassis or just more disks.

## Backlog — not now

- [ ] kubeconform or [`flux-schema`](https://github.com/fluxcd/flux-schema)
      validation in CI *(own recommendation — the reference repo does not do this)*.
- [ ] `tofu validate` + `tofu fmt -check` in CI for PRs touching `tofu/`, once per
      root (`tofu/cloudflare/`, `tofu/proxmox/`). Needs no credentials, but
      `tofu init` downloads providers, so the job isn't hermetic.
      See `tofu/README.md#versions` for the incident that motivated this
      (Renovate bumped a `versions.tf` without refreshing the lock file, and every
      tofu command failed on a fresh checkout for six days, unnoticed).
- [ ] Loki + Promtail for logs — wants its own storage answer first; the
      dedicated worker1 data disk on `archive-pool` in
      [`archive/DISK-SPACE-HEADROOM.md`](archive/DISK-SPACE-HEADROOM.md) (phase C)
      is the fit.
- [ ] A dedicated data disk for `k3s-worker1` on `archive-pool`, for the TSDB and
      the other `local-path` volumes. Not needed at ~39% free; do it if the TSDB
      needs more than ~6 GiB (longer retention, Loki) or worker1's `/` falls under
      25% free despite the kubelet image-GC setting. The procedure is phase C of
      [`archive/DISK-SPACE-HEADROOM.md`](archive/DISK-SPACE-HEADROOM.md).
- [ ] Talos Linux for the k3s nodes — the real endgame for declarative node
      config, but a rebuild.
- [ ] Gateway API / Envoy Gateway instead of Traefik Ingress (CRDs already present).

## Related

- [`GITOPS.md`](GITOPS.md) — per-tool current reference; "Explicitly rejected"
  there has the standing decisions that are *not* backlog (closed questions,
  not open ones)
- [`archive/GITOPS-MIGRATION.md`](archive/GITOPS-MIGRATION.md) — the completed
  seven-phase migration this backlog grew out of

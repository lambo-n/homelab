# GPU VM — Intel Arc Pro B70 passed whole to one LLM guest

**VM 105 (`llm`, `192.168.50.107`)** is a dedicated guest with the host's only
GPU passed through whole, running a local inference stack for the rest of the
homelab and the owner's workstation. For how it was built — the passthrough
work, the ATS hard-lockup, the Resizable BAR saga — see
[`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md). This file is the current
state: what's running, how it's configured, and how to reach it.

---

## Hardware and VM configuration

| | |
|---|---|
| Guest | `q35` + OVMF, `cpu host`, 8 vCPU (unpinned — the host has one NUMA node), 128 GiB RAM (`balloon 0` — a passthrough device pins all guest memory) |
| Disks | 32 GiB root on `local-lvm`; 1400 GiB models disk on `llm-pool` (single ZFS disk on `sde`, no redundancy — see [`HARDWARE.md`](HARDWARE.md)) |
| GPU | Intel Arc Pro B70, 32 GiB VRAM, passed through whole via the `arc-b70` PCI mapping (`hostpci0: mapping=arc-b70,pcie=1`). Host driver `vfio-pci`; no k3s node or other guest sees it |
| Kernel requirement | `pci=noats` on the **host** kernel command line — passthrough with ATS enabled hard-locks the host. Never remove it while this card is passed through |
| Resizable BAR | **Full 32 GiB, CPU-visible.** The card defaults to a 256 MiB BAR; `gpu-rebar.service` resizes it to 32 GiB at every host boot, before guests start. Model loads are disk/CPU-bound, not BAR-bound, once resized |
| Guest OS | Ubuntu 24.04 LTS on the HWE kernel (≥ 6.17) — the GA kernel predates driver support for this card |
| GuC firmware | **70.72.1**, from upstream `linux-firmware` (commit `4291fa65d305`), in `/lib/firmware/updates/xe/bmg_guc_70.bin`, which overrides noble's older `70.44.1` blob. See *GuC firmware override* below |
| Snapshots | None. `llm-pool` is deliberately excluded from `sanoid.conf` — model weights are re-downloadable, so there's nothing worth snapshotting |
| OpenTofu | Authored and created by `tofu apply` (not imported), `tofu/proxmox/proxmox-llm-vm.tf`. `prevent_destroy` is on. Its own scoped API token (`tofu@pve!llm`) can write to `/vms/105` only — see `tofu/README.md` |

**`gpu-rebar.service`** (`scripts/gpu-rebar.sh` + `.service`, installed on the
host): runs before `pve-guests.service` on every host boot. It replays the
sequence that actually releases the card's 56 GiB SR-IOV VF BAR reservation —
attempting 32 GiB first (which fails and releases the reservation), then 4 GiB,
then 32 GiB again — and always rebinds both the GPU and its audio function to
`vfio-pci` on exit. A failed resize leaves the card usable at a smaller BAR; it
never blocks boot. Check `journalctl -u gpu-rebar -b` after any host reboot.

**GuC firmware override:** the HWE kernel's `xe` driver asks for a newer
Battlemage GuC than noble's `linux-firmware-intel-graphics` ships. It runs on
the older one but logs "is recommended" at every boot. Upstream's
`xe/bmg_guc_70.bin` sits in `/lib/firmware/updates/xe/` (uncompressed, sha256
`de81c75f…6985ab398b`). The kernel searches `updates/` first and tries
uncompressed names before `.zst`, and `dpkg` never writes there. The initramfs
was rebuilt after installing it, so an early-loaded `xe` gets the same blob.

> ⚠️ **The override shadows every future Ubuntu update of this blob.** When
> `apt-cache policy linux-firmware-intel-graphics` shows a new version, check
> the GuC version it ships. If it's the same or newer, delete the override,
> run `sudo update-initramfs -u`, and reboot.

Checking it (on the guest):

| Command | Healthy |
|---|---|
| `sudo dmesg \| grep -i guc` | `Using GuC firmware from xe/bmg_guc_70.bin version 70.72.1` on GT0 and GT1; no `is recommended` line |
| a chat completion to `:8080/v1` | a correct answer at normal speed (`chat`: ~79 tok/s generation) |

History: [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md) → *GuC firmware override*.

### Fan noise and power profiles

The B70 (ASRock, a blower card) is not a noise problem: its own fan stays
level with or below the server's chassis fans at every cap tested. The loud,
high-pitched noise under sustained GPU load is the **host's PSU fans**: two
800 W redundant supplies whose small fans are run by the PSUs' own firmware,
not by iDRAC, and which spin up once the extra load heats the PSU compartment
([`HARDWARE.md`](HARDWARE.md#power-supplies-and-the-psu-fan-noise)). Every
GPU watt also passes through the PSUs, but the GPU power cap **only delays**
the PSU fans; it doesn't prevent them:

- **The PSU fans** follow heat built up in the PSU housing, not instantaneous
  draw. At 180–200 W they come on within seconds to minutes; at lower caps the
  housing heats more slowly, but under sustained load it still gets there and
  the fans still come on. They run at full speed or not at all, and the fitted
  ones are quieter than stock but still bothersome.
- **The GPU fan** follows the package temperature, with a firmware cliff near
  **70 °C**: ~1,300–1,900 RPM below it, 3,100–3,650 RPM above. The package
  stays at or below 69 °C up to a 200 W cap, so only the stock 275 W cap
  (`normal`) reaches the cliff (6–25 min of heavy load).

Measured at fixed caps under steady `qwen3.8-27b` load (listening
rating for the whole server, 1 = inaudible … 5 = unbearable). Each step
holds for at most 5 minutes, too short for the PSU housing to heat up at the
lower caps, so the *Heard* column shows how soon the PSU fans start, not
whether they do:

| Cap | GPU fan | Package | Generation | Prefill | Heard |
|---|---|---|---|---|---|
| 140 W | ~1,675 RPM | 66 °C | 13.6 tok/s | ~364 tok/s | 2 |
| **160 W** (`quiet`) | ~1,900 RPM | 66–67 °C | 15.6 tok/s | ~417 tok/s | 2, level with the chassis fans |
| 180 W | ~2,165 RPM | 68 °C | 16.7 tok/s | ~453 tok/s | 2–4, PSU fans at times |
| 200 W | ~2,370 RPM | 69 °C | 17.0–17.3 tok/s | ~450 tok/s | 4–5, PSU fans constantly |
| **275 W** (`normal`, stock) | 3,100+ RPM | 70+ °C | ~18.5 tok/s | ~477 tok/s | PSU fans |

The *Heard* ratings are for the PSUs' stock fans; the replacements fitted now
are quieter at full speed.

Generation is memory-bound: above 180 W the card gains almost nothing. Below
140 W it falls off fast (9.3 tok/s at 120 W). The hottest sensor is VRAM
(82–84 °C from 160 W up, limit 105 °C), which the fan doesn't track.
Raw runs: [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#b70-fan-and-coil-whine-sweep-2026-11-21).

**The GPU fan can't be controlled on this driver**, which doesn't matter for noise. Stock `xe` exposes
`fan1_input` read-only and no `pwm*`; `xpu-smi config -d 0` shows
`Fan 0: N/A`, so its `--fanspeed` / `--fancurve` options have nothing to act
on; and the board's late-binding fan firmware
(`xe/fan_control_8086_e223_1849_6025.bin`) isn't shipped, so
`lb_fan_control_version` reads `0.0.0.0`. Neither is voltage (no undervolt).
What *is* writable is the power cap (`hwmon/power1_cap`, µW) and the clock
ceiling (`tile0/gt0/freq0/max_freq`, 400–2,800 MHz in 50 MHz steps). The cap
is what matters: at 160–180 W a 2,400 MHz ceiling gave the same watts,
temperatures, fan speed and tok/s as 2,800, because the cap already holds the
clock below it.

**`gpu-profile`** (`scripts/llm/gpu-profile` → `/usr/local/sbin/`) sets one of
three profiles and saves it to `/etc/gpu-profile` (outside `/etc/llama`, which is `750` for the API keys, so `status` works without sudo);
**`gpu-profile.service`** reapplies it at boot, before the inference services,
because both settings are runtime-only. `sudo llm-mode status` shows the saved
profile. The profile is independent of the mode: agent-3.8 mode can run quiet.

| Profile | Power cap | Clock ceiling | |
|---|---|---|---|
| `normal` | 275 W | 2,800 MHz | stock, full speed; the PSU fans run under sustained load |
| `quiet` | 160 W | 2,800 MHz | delays the PSU fans, which still come on under long sustained load; ~16% slower generation than `normal` |
| `ultra-quiet` | 100 W | 2,800 MHz | PSU fans stay off through hours of interactive load; for Qwen 4 (A3B) models, not the dense 27B |

`normal` is stock rather than a middle cap because no middle cap keeps the
PSU fans off, and a middle cap only delays them slightly more than stock does.
`quiet` buys quiet for shorter bursts of work, not for sustained load.

`ultra-quiet` keeps the host near 320 W (median of
`node_hwmon_power_average_watt{instance="pve"}`, the host's ACPI power meter),
inside the range where PSU 2 wakes from Hot Spare
([`HARDWARE.md`](HARDWARE.md#power-supplies-and-the-psu-fan-noise)), and the
PSU fans stay off: 5½ hours of interactive Hermes use on `uncensored-4-agent`,
up to 390k tokens of context, never brought them on. The cost depends on the
model. Qwen4-35B-A3B reads only ~3B parameters per token, so it still
generates fast:

| `uncensored-4-agent` at 100 W | Generation | `quiet` (160 W) |
|---|---|---|
| Under 50k in context | ~50 tok/s | ~52 tok/s |
| 100–150k | ~27 tok/s | ~43 tok/s |
| 150–200k | ~23 tok/s | ~37 tok/s |
| 250–300k | ~18 tok/s | ~31 tok/s |
| 350–400k | ~14 tok/s | ~26 tok/s |

Generation slows with context at about 19 ms per token plus 0.14 ms per
1,000 tokens in context. Prompt processing runs at ~236 tok/s on batches of
1,000 tokens or more. The dense 27B reads all 27B parameters per token and
already falls to 9.3 tok/s at 120 W, so `ultra-quiet` suits it poorly.
Rates per request are in the `print_timing` lines of
`journalctl -u llama-router`.

Each profile is one command, kept across reboots:

```bash
sudo gpu-profile ultra-quiet
```
```bash
sudo gpu-profile quiet
```

The card idles at ~44 W (from `hwmon/energy1_input`), so a useful cap sits
well above that; the driver publishes no minimum, and a cap the card clamps
prints `asked … card reports …`.

> ⚠️ **`gpu-profile set W MHZ` isn't saved.** It's for experiments; the
> saved profile comes back at the next boot or with `sudo gpu-profile apply`.

Install (on the guest, from a copy of `scripts/llm/`):

```bash
sudo install -m 755 gpu-profile llm-mode /usr/local/sbin/
```
```bash
sudo install -m 644 gpu-profile.service /etc/systemd/system/
```
```bash
sudo systemctl daemon-reload
```
```bash
sudo systemctl enable --now gpu-profile.service
```

Checking it:

| Command | Healthy |
|---|---|
| `gpu-profile status` | `saved:` and `power cap:` / `max clock:` match the same row of the table above |
| `sudo gpu-profile apply` | `profile <saved>` then `power cap … W, max clock … MHz` matching it; a value the card refused prints `asked … card reports …` and exits 1 |
| `node_hwmon_power_cap_watt{instance="llm"}` in Prometheus | the saved profile's cap: `275`, `160` or `100` |
| `systemctl status gpu-profile` after a VM reboot | `active (exited)`, log line `profile ultra-quiet`, `profile quiet` or `profile normal` |

---

## The inference stack

`llama.cpp` (`1.1.1-dev`, build 2223, commit `d3178706`, built with Intel
SYCL/oneAPI — roughly 2× faster than Vulkan on this card) running as two
systemd services on the guest, both system user `llama`, plus an
image-generation server that has the card to itself (*Image generation*
below). The services run `/models/src/llama.cpp-live`, a symlink to the
build's own directory (`llama.cpp-b2223`), so a new build sits beside the
old one and switching or rolling back is one `ln -sfn`
([`runbooks/ADD-LOCAL-MODEL.md`](runbooks/ADD-LOCAL-MODEL.md) → 1b):

| Service | Port | Serves | Notes |
|---|---|---|---|
| `llama-fast.service` | 8081 | **Qwen3.5-4B**, `-c 8192`, always loaded | thinking disabled, `-n 2048` cap |
| `llama-router.service` | 8080 | preset models below, `--models-max 1` | loads on first request, evicts the previous preset (LRU); 48 GiB prompt cache in host RAM (`cache-ram`, `models.ini` `[*]`, *Prompt cache* below) |
| `llama-humanizer.service` | 8083 | **humanizer** 12B Q8_0, `-c 8192` | only beside the `qwen4-35b-humanizer` preset: `llm-autoswitch` starts it when the router loads that preset and stops it when the router evicts it ([*humanizer*](#humanizer) below) |
| `sd-server.service` + `sd-proxy.service` | 8082 | **FLUX.2-dev**, image mode only | not enabled; `sudo llm-mode image` stops every other model on the card first |

**Router presets**, in `/etc/llama/models.ini`. Adding, renaming or resizing
one means every step in [`runbooks/ADD-LOCAL-MODEL.md`](runbooks/ADD-LOCAL-MODEL.md).
A Qwen preset carries the Qwen version in its name (`qwen3.8-27b`,
`heretic-3.8`, `qwen4-35b`, `uncensored-4`, and the
`agent-3.8`/`heretic-3.8`/`agent-4`/`uncensored-4` modes), so each
generation's presets sit beside the last instead of replacing them:

| Preset | Model | Context (beside `fast`) |
|---|---|---:|
| `qwen3.8-27b` | Qwen3.8-27B UD-Q6_K_XL | 65,536 (sized to leave room for `whisper-server` — see [`VOICE.md`](VOICE.md)) |
| `heretic-3.8` | Qwen3.8-27B "Brainwaves HERETIC" NEO-CODER Q6_K (community fine-tune, uncensored), MTP speculative decoding | 65,536 |
| `qwen4-35b` | Qwen4-35B-A3B UD-Q4_K_XL, engram in host RAM, no MTP | 147,456 |
| `qwen4-35b-humanizer` | the `qwen4-35b` GGUF, routed experts of layers 0–26 in host RAM, beside `fast`, whisper and `llama-humanizer` | 114,688 |
| `uncensored-4` | Qwen4-35B-A3B "Uncensored" AD-Q4_K_M (AtomicChat's abliteration, opt-in), engram in host RAM, no MTP | 196,608 |
| `chat` | Qwen3.6-35B-A3B UD-Q4_K_XL | 262,144 (full) |
| `qwen3.8-27b-agent` | Qwen3.8-27B UD-Q6_K_XL, alone, MTP speculative decoding | 163,840 (`sudo llm-mode agent-3.8` first — stops `llama-fast`) |
| `heretic-3.8-agent` | the `heretic-3.8` GGUF, alone, MTP speculative decoding | 196,608 (`sudo llm-mode heretic-3.8` loads it) |
| `qwen4-35b-agent` | the `qwen4-35b` GGUF, alone, no MTP | 507,904 (`sudo llm-mode agent-4` loads it) |
| `uncensored-4-agent` | the `uncensored-4` GGUF, alone, no MTP | 540,672 (`sudo llm-mode uncensored-4` loads it) |

**`qwen3.8-27b-agent` decodes speculatively with the model's own MTP head**
(`spec-type = draft-mtp`, two draft tokens, q8_0 draft KV cache): about
**39 tok/s** generation against 18.5 without it. Code accepts 89–94% of
drafted tokens; prose about 47%, so prose gains less. Prompt processing is
unchanged (~660 tok/s on a 68k prompt, so a full window takes minutes),
and generation holds ~41 tok/s with that 68k prompt in context.

> ⚠️ **The MTP layer's KV cache is why this preset is 163,840, not 195,072.**
> At 195,072 the load fails with `UR_RESULT_ERROR_OUT_OF_DEVICE_MEMORY` even
> with a q8_0 draft cache. 163,840 leaves ~1 GiB free (33.2 GB in use);
> 180,224 loads with ~250 MB. Hermes' `context_length` must match `ctx-size`.

| Check | Healthy |
|---|---|
| `journalctl -u llama-router \| grep "draft acceptance"` after a request | `draft acceptance = 0.8…–0.9…` on code, `mean len` ≈ 2.8 |
| `llm_gpu_vram_used_bytes` in `/var/lib/prometheus/node-exporter/llama.prom` with the preset loaded | ≈ 33.2 GB |

**`heretic-3.8` runs MTP beside `fast`.** Its Q6_K is 1.27 GB lighter than
UD-Q6_K_XL, enough for the draft cache at 65,536: about **43 tok/s**, 84%
acceptance on code, and 29.1 GB on the card with `fast` and `whisper` running
beside it. Its GGUF embeds an older Qwen template that raises on mid-conversation
system messages, so the preset uses the patched base template (same tokenizer).

**`heretic-3.8-agent` is the same model with the card to itself**, at
196,608 context, 3× `heretic-3.8`'s. The KV plus MTP draft cache costs about
46 KiB per token at q8_0, and the lighter weights buy ~27k tokens over
`qwen3.8-27b-agent`. Under a 68k-token prompt it peaks at 31,788 MiB
(33.3 GB, ~0.9 GB free), prefills at ~657 tok/s and generates ~29 tok/s with
that prompt in context. 180,224 is the fallback if a llama.cpp upgrade grows
the compute buffers.

| Check | Healthy |
|---|---|
| `sudo llm-mode heretic-3.8` | `heretic-3.8-agent loaded alone` |
| `curl` `/slots?model=heretic-3.8-agent` | `n_ctx` 196608 |
| `llm_gpu_vram_used_bytes` with it loaded, after a long prompt | ≈ 33.3 GB |

**`qwen4-35b` is Qwen4-35B-A3B**, a mixture-of-experts model with ~3B of
its 35B parameters active per token and a 20B-parameter n-gram embedding
(the "engram"). Unsloth's UD-Q4_K_XL comes in two splits: the weights
(24.7 GB, on the card) and the engram (11.5 GB, `per_layer_token_embd`).
Part 1 also holds an MTP head, which the presets leave unused (the router
logs `unused tensor blk.40.nextn…`): drafting with it was no faster on code,
~40% slower on prose and with a long prompt in context, and its draft cache
costs 2.5 GB of VRAM. llama.cpp reads any tensor over 4 GiB lazily from the
memory-mapped file (`--lazy-mode auto`, the default), so the engram lives in
the guest's page cache and never takes VRAM. Measured on this card: about
22.9 GiB fixed plus 15.8 KiB per token of context, so it fits far more
context than the 27B.

| Under a 68,583-token prompt | `qwen4-35b` (147,456, beside `fast` + whisper) | `qwen4-35b-agent` (507,904, alone) |
|---|---|---|
| Prompt processing | ~490 tok/s, whisper answering in ~0.55 s | ~490 tok/s |
| Generation, 68k in context | ~35–55 tok/s | ~40–55 tok/s |
| Generation, short prompt (code) | ~40–46 tok/s | ~45–51 tok/s |
| Peak VRAM | 31,450 MiB, 1.2 GB free | 31,656 MiB, 1.0 GB free |

> ⚠️ **SYCL has no kernel for Qwen 4's sparse attention over K/V rows.** At
> load the router logs `Flash Attention over K/V rows not supported, set to
> disabled` and takes the mask path (`TOP_K_MASK`), which runs on the card
> but reads every cached token, so prompt processing and long-context
> generation slow down as the window fills. That is the cost the CUDA and
> Vulkan backends avoid; it is a missing kernel, not a misconfiguration.
> `GGML_SYCL_SPARSE_FA=1` doesn't change it.

> ⚠️ **One long-prompt answer in 22 came back as garbage**, a run of
> repeated symbols (`**//////…`), with no error logged. It was `uncensored-4`
> at 196,608 beside `fast` + whisper, and its prefill ran at ~820 tok/s
> against the usual ~490. Thirteen more full 68k prefills, on that
> configuration and the others, were all coherent, so the cause is unknown;
> the likeliest is a numerical fault in the SYCL attention path, which has
> known NaN cases in `test-backend-ops` (BACKLOG). If an answer is a run of
> one symbol, send the request again.

| Check | Healthy |
|---|---|
| `sudo llm-mode agent-4` | `qwen4-35b-agent loaded alone` |
| `llm_gpu_vram_used_bytes` with `qwen4-35b-agent` loaded | ≈ 33.1 GB idle. The GGUF is 36.2 GB, so a load that fits at all has left the engram in host RAM |

**`uncensored-4` is an opt-in, uncensored Qwen 4**: AtomicChat's
[Qwen4-35B-A3B-Uncensored](https://huggingface.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF)
AD-Q4_K_M at revision `220263cd`, an abliteration of the base model (the
refusal direction projected out of the weights). Use `qwen4-35b` unless a
refusal is in the way. It matched `qwen4-35b` on code (executed against
tests), arithmetic, logic, facts, strict JSON output and tool calls in spot
checks, but the publisher's own figures for the method show it drifting from
the base model (about 5 MMLU points lost on a related build), which a handful
of checks can't rule out.

Its weights are ~1 GB lighter than Unsloth's, so it takes more context in
both modes: 196,608 beside `fast` + whisper, 540,672 alone. Its engram is Q5_0
(14.1 GB), held in host RAM the same way. Like `qwen4-35b` it runs without MTP;
its MTP head is an older one that accepts even fewer drafts (~65% on code).

| Under a 68,583-token prompt | `uncensored-4` (196,608, beside `fast` + whisper) | `uncensored-4-agent` (540,672, alone) |
|---|---|---|
| Prompt processing | ~495 tok/s, whisper answering in ~0.55 s | ~490 tok/s |
| Generation, 68k in context | ~40–55 tok/s | ~40–55 tok/s |
| Generation, short prompt (code) | ~40–53 tok/s | ~45–54 tok/s |
| Peak VRAM | 31,514 MiB, 1.1 GB free | 31,442 MiB, 1.2 GB free |

> ⚠️ **The upstream GGUF aborts on SYCL; the preset loads a patched copy.**
> AtomicChat stores `blk.1.ple_conv1d.weight` as BF16. SYCL's `supports_op`
> accepts `CONV_2D_DW` for any kernel type, then asserts F32/F16 in
> `conv2d-dw.cpp:123` at the first request, and `-ot …=CPU` doesn't avoid
> it. [`scripts/llm/gguf-bf16-to-f16`](scripts/llm/gguf-bf16-to-f16) converts
> that one 64 KiB tensor in a copy of part 1
> (`…-F16conv-00001-of-00002.gguf`, hash in `SHA256SUMS`); part 2 of the same
> name is a symlink to the original, because llama.cpp finds a split by name.
> A re-download, or a new revision, needs the script run again on the copy.

| Check | Healthy |
|---|---|
| `sha256sum -c SHA256SUMS` in `/models/gguf` | `…Uncensored-AD-Q4_K_M-F16conv-00001-of-00002.gguf: OK` |
| `sudo llm-mode uncensored-4` | `uncensored-4-agent loaded alone` |
| A first request to either preset | an answer, not a `GGML_ASSERT` in `journalctl -u llama-router` |

History, the build comparison and the MTP measurements:
[`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#qwen-4-presets-and-llamacpp-build-2223-2026-12-11).

**`humanizer` takes a draft and returns a rewrite**, nothing else: send the
draft as the only user message, with no system prompt (`cat draft.txt | llm -m
humanizer`). It is [jialinyyzz/humanizer](https://huggingface.co/jialinyyzz/humanizer)
12B Q8_0, a Gemma 4 fine-tune, at about 29 tok/s. Its window is 8,192
tokens for instruction, draft and rewrite together, the model card's budget
(the GGUF claims 262,144 from the base model, but the fine-tune targets
8,192), so `humanize` splits a draft at paragraph breaks into parts of up to
900 words. Hermes can't use it as a session model, so its humanizer skill runs
`humanize` (`scripts/llm/humanize`), which writes three versions to
`~/humanized/` and lists what each lost or changed. Proofread them: it keeps
numbers well, but rewords direct quotes and its English can be rough. No
other model should touch the result, because AI detectors then flag it.
It runs beside its own Qwen 4 preset: [*humanizer*](#humanizer) below.

**The four Qwen3.8-27B presets read images**, with the image encoder on the
CPU (`mmproj`, `mmproj-offload = false` in each). Send an OpenAI-style
`image_url` content part. A screenshot scaled to 960 px wide is about 510
image tokens and takes ~17 s to encode; a 1920×1080 one is about 2,070
tokens and takes roughly four minutes. Scale screenshots down before sending
them:

```bash
adb exec-out screencap -p | magick - -resize 960x /tmp/frame.png
```

The projector is
`Qwen3.8-27B-TurboFCFusion-735-882-NEO-CODER-MAX-mmproj-F16.gguf` (0.93 GB,
from the HERETIC fine-tune's repository). It is the base model's vision
tower, so it serves `qwen3.8-27b` and `qwen3.8-27b-agent` as well. It stays on
the CPU because on the card it costs ~1.3 GB, and none of these presets has
that to spare: `heretic-3.8` beside `fast` and whisper ran out of headroom,
and `heretic-3.8-agent` would have to drop to 163,840. On the GPU an image
takes ~1 s. The Qwen 4 presets have no projector, so they don't read images.

| Check | Healthy |
|---|---|
| A 960-px image with a question, to any 27B preset | a correct answer; `prompt_tokens` ≈ 513 |
| The same request to `chat`, `humanizer` or a Qwen 4 preset | `500`, `image input is not supported` |
| `llm_gpu_vram_used_bytes` with a 27B preset loaded | the figure that preset's own check gives |

> ⚠️ **`llm_gpu_vram_used_bytes` counts memory once it is touched.** Right
> after `sudo llm-mode normal`, `fast` and whisper read ~1.5 GB; after they
> have served requests, ~5.5 GB. A preset's KV cache likewise grows as
> its context fills. Judge whether a preset fits from a load after real use,
> not from a fresh start.

History: [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#vision-projector-on-the-27b-presets-2026-12-08).

> ⚠️ **Any request naming another preset evicts it** (`--models-max 1`),
> including `GET /slots?model=heretic-3.8`, which loads the preset it names.
> Poll `/slots` only for the preset that is already loaded.

History and the benchmark table: [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#mtp-speculative-decoding-on-qwen27-agent-2026-10-15).

`llm-mode agent-3.8|heretic-3.8|agent-4|uncensored-4|music-instrument|normal|image|status`
(on the guest) switches between the always-on `fast` service, the
long-context solo modes, image mode and music mode (*Music generation*
below). **`sudo llm-mode agent-4`** and **`sudo llm-mode uncensored-4`** do
for `qwen4-35b-agent` and `uncensored-4-agent` what `heretic-3.8` mode does
for `heretic-3.8-agent`.
**`sudo llm-mode heretic-3.8`** stops `fast` and `whisper-server` and loads
`heretic-3.8-agent` through the router's `/models/load`, so it is the only
model on the card, at 196,608 context. Home Assistant has no speech-to-text
until `sudo llm-mode normal`.
`llm_mode` reports `agent-3.8`, `heretic-3.8`, `agent-4` and `uncensored-4`
mode as `agent`,
because the metric classifies by unit state and both run the router without
`fast`.
`llama-fast.service` `Wants=whisper-proxy.service`, so however `fast` starts,
`whisper-server` and its proxy start with it. All models live in `/models`
(the `llm-pool` disk) and are checksum-verified against Hugging Face at
download time, except `heretic-3.8`'s GGUF, the vision projector and
`uncensored-4`'s patched part 1, which match no upstream file: their hashes
are in `/models/gguf/SHA256SUMS`
(`sha256sum -c` there). Llama 3.1 8B Q8_0 is also downloaded but not wired into a
preset today.

**`llm-autoswitch` switches mode on demand**, so a client that changes
model (`hermes -m`, Hermes' `/model`, `llm -m`) gets the card it needs
without `sudo llm-mode` first. It polls the router's `/models` once a second
and, for the preset being loaded or held, does what `llm-mode` would:
`qwen3.8-27b-agent` stops `fast`; `heretic-3.8-agent`, `qwen4-35b-agent`
and `uncensored-4-agent` stop `fast` and `whisper-server`; and any other
preset starts `fast` again (whisper with it). Separately, it starts
`llama-humanizer` while `qwen4-35b-humanizer` is loading or loaded and stops
it otherwise ([*humanizer*](#humanizer)).
A solo preset loaded beside `fast` holds its weights but fails with
`UR_RESULT_ERROR_OUT_OF_DEVICE_MEMORY` at its first request, about 20 s after
the load starts; stopping `fast` takes a second or two, well inside that. It
reads only `/models`, because a request naming a preset loads it (⚠️ above),
and with the router stopped (image and music modes) it changes nothing. A new
solo preset needs its own branch in `scripts/llm/llm-autoswitch`, or the
script starts `fast` beside it.

Install (on the guest, from a copy of `scripts/llm/`):

```bash
sudo install -m 755 llm-autoswitch /usr/local/sbin/
```
```bash
sudo install -m 644 llm-autoswitch.service /etc/systemd/system/
```
```bash
sudo systemctl daemon-reload
```
```bash
sudo systemctl enable --now llm-autoswitch.service
```

| Check | Healthy |
|---|---|
| `systemctl is-active llm-autoswitch` | `active` |
| In normal mode, `hermes -m qwen3.8-27b-agent chat -q "Reply with just OK"`, then `journalctl -u llm-autoswitch -n 5` | `OK`; `qwen3.8-27b-agent requested: stopping llama-fast (agent-3.8 mode)` |
| Then `llm -m qwen3.8-27b "Reply with just OK"` and `sudo llm-mode status` | `OK`; `mode: normal` |

**Access control:** every model role, every port answers `401` without an API
key, except `/health`, which answers `200` to anyone on the LAN. Three keys exist in `/etc/llama/api-keys` (owner, cluster, agents), each a
64-character line generated with `openssl rand -hex 32`.

**Firewall (`ufw` on the guest):** Port 22 open from anywhere (ProxyJump SSH
arrives via the tailscale gateway). Ports 8080 (the router), 8082 (image
generation) and 8083 (the humanizer) are open to `192.168.50.0/24`, which
includes the gateway (`192.168.50.102`) that routed tailnet traffic arrives
as, so tailnet members reach them too; the tailnet policy grants `.107`
`tcp:8080`, `tcp:8082` and `tcp:8083` and nothing else ([`GITOPS.md`](GITOPS.md#tailscale-host)). Port 8081 is LAN-only:
open to `192.168.50.0/24` but explicitly denied to `.102`. ufw cannot tell
tailnet devices apart, so the tailnet policy is the only filter on who reaches
8080/8082/8083 from outside; the API key is the second. History:
[`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#router-opened-to-the-tailnet-2026-10-15),
[`…#image-generation-opened-to-the-tailnet-2026-10-16`](archive/GPU-VM-BUILD.md#image-generation-opened-to-the-tailnet-2026-10-16).
Ports 9100
(node-exporter) and 10200/10300 (Wyoming Piper and Whisper, for Home Assistant)
are open to the three k3s node IPs only, so the dev VM cannot reach the Wyoming
ports directly.

### humanizer

**The humanizer runs as `llama-humanizer.service` on :8083, beside the
router's `qwen4-35b-humanizer` preset**, so the Qwen 4 that drives `humanize` stays
loaded while the humanizer works. The router holds one preset at a time
(`--models-max 1`), so the humanizer can't be a preset beside it;
`llm-autoswitch` starts the unit when the router loads `qwen4-35b-humanizer`
and stops it when the router holds anything else, since no other preset
leaves room for it. `humanize` asks the router for that preset itself when
:8083 doesn't answer; `llm -m humanizer` doesn't, so it needs the pair up.

The split, beside `fast` and whisper:

| On the card | MiB |
|---|---:|
| `fast` + whisper, after use | 5,945 |
| humanizer, 8,192 context, f16 KV | 13,145 |
| `qwen4-35b-humanizer`, 114,688 context, with staging for experts copied up for prompt batches | ~12,000 |
| peak, all four in use (measured) | 31,094 |
| free | ~1,560 |

`n-cpu-moe = 27` keeps the routed experts of layers 0–26 in host RAM
(464 MiB a layer for 0–15, 498 for 16–23, 562 for 24–39; layer 40 is the MTP
head, not loaded). Prompt batches copy the experts they use up to the card;
decoding runs those layers' experts on the CPU, so the preset decodes slower
than `qwen4-35b`: 19–29 tok/s on the `ultra-quiet` profile, ~7 while the
humanizer is generating too. Its job (save the draft, run `humanize`, report
the paths) is short, so the speed matters little. Moving one more layer onto
the card costs 562 MiB and would leave ~1 GB free; on
`UR_RESULT_ERROR_OUT_OF_DEVICE_MEMORY` raise `n-cpu-moe` by one.
History, the options weighed and the per-layer sizes: [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#humanizer-beside-qwen-4-2026-12-14).

| Check | Healthy |
|---|---|
| `llm -m qwen4-35b-humanizer "Reply with just OK"`, then `sudo llm-mode status` | `OK`; `humanizer: active` |
| `llm_gpu_vram_used_bytes` after a `humanize` run | ~32.6 GB (~1.6 GB free) |
| `llm -m qwen4-35b "Reply with just OK"`, then `journalctl -u llm-autoswitch -n 2` | `OK`; `qwen4-35b loaded: stopping llama-humanizer` |

Install (on the guest, from a copy of `scripts/llm/`), then `models.ini`
([`runbooks/ADD-LOCAL-MODEL.md`](runbooks/ADD-LOCAL-MODEL.md) → 3), with
`llm-autoswitch`, `llama-metrics`, `llm-reboot`, `llm-mode` and
`needrestart-llm.conf` from the same copy:

```bash
sudo install -m 644 llama-humanizer.service /etc/systemd/system/
```
```bash
sudo systemctl daemon-reload
```
```bash
sudo ufw allow from 192.168.50.0/24 to any port 8083 proto tcp
```

The unit is not enabled; `llm-autoswitch` starts it.

### Prompt cache

**The router keeps 48 GiB of the guest's RAM for saved prompt states**
(`cache-ram = 49152` in [`scripts/llm/models.ini`](scripts/llm/models.ini)
`[*]`; llama.cpp's default is 8 GiB). Every preset has a single slot
(`parallel = 1`). When a request with a different prompt takes it, llama.cpp
saves the slot's state to this cache. When the first conversation's next
request arrives, it restores the matching prefix instead of reading it
again. A restore takes 1–5 s. Reading a 200k-token history from scratch, at
400–650 tok/s, takes five to eight minutes.

The key sits in `models.ini` rather than in `llama-router.service`'s
`ExecStart`, because each preset runs as a child process of the router and
takes its flags from the preset file. `[*]` keys reach every child.

**Why 48 GiB:** one long agent session's state is 4–7 GB (`uncensored-4-agent`
at 200–330k tokens, `qwen3.8-27b-agent` near its 163,840 window). 48 GiB holds
two such sessions plus the goal supervisor's. The rest of the guest's 128 GiB
is for the Qwen 4 engram in the page cache (11.5–14.1 GB) and the OS. All of
it is pinned, because of the passthrough GPU (`tofu/proxmox/proxmox-llm-vm.tf`).

**The goal supervisor is the main user.** Each review by Hermes'
goal-supervisor plugin is a fresh 6–10k-token prompt that takes the slot and
displaces the worker. With the worker's state in the cache, the worker's next
turn resumes in seconds, not minutes.

> ⚠️ **The cache belongs to the loaded preset's process.** A request that
> names another preset (`--models-max 1`), a restart of `llama-router` or a
> reboot empties it, and the next request re-reads its whole history.

> ⚠️ **At the default log level the router logs no line for a save or a
> restore.** Read it from the numbers: `selected slot by LCP similarity,
> f_sim_best = 0.33` says only a third of the prompt matched what the slot
> held, so a `prompt eval` of a few dozen tokens after it means the rest came
> from the cache. A low `prompt eval` count with `f_sim_best` near 1.0 is
> ordinary in-slot reuse and proves nothing about the cache.

| Check | Healthy |
|---|---|
| `free -g` on the guest | `Mem: total` ≈ 125, swap 0 |
| With a preset loaded, `ps -eo args \| grep "[l]lama-server.*--alias"` | the arguments include `--cache-ram 49152` |
| **Restore test:** read files in one Hermes session until it is past 30k tokens; run `hermes chat -q "Reply with just OK"` from another shell; send the first session one more short message (`hermes chat --resume <id> -q …`). Watch `journalctl -u llama-router -f \| grep -E "prompt eval time\|stop processing\|LCP similarity"` | the resumed request's `prompt eval time = … / N tokens` shows N in the tens to low thousands, while `stop processing: n_tokens` is the full 30k+. A 40,146-token session on `qwen3.8-27b-agent` resumed reading 28 tokens in 0.5 s, and a 54,934-token one on `qwen4-35b-agent` reading 26 in 0.45 s. A re-read shows N ≈ the whole context |
| `free -g` on the guest during a long Qwen 4 session (`sudo llm-mode agent-4`) | *available* stays above 15 GiB, with the engram in the page cache and the prompt cache filling |
| `journalctl -u llama-router --since -1d \| grep -c "making room for prompt cache entry"` | a handful a day, evicting small entries. Many a day mean the cache is too small for the sessions in use |

History and the restore-test numbers:
[`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#prompt-cache-and-128-gib-ram-2026-12-11).

### Consumers

- **Cluster apps** — `http://192.168.50.107:8080/v1` (router) or `:8081/v1`
  (`fast`), with the cluster API key (delivered via SOPS).
- **CLI chat** — Simon Willison's `llm` (0.35, via `pipx`) on the guest itself,
  configured from `scripts/llm/extra-openai-models.yaml`.
- **Coding: Aider** (`~/.local/bin/aider`) on the dev VM, against the router
  (`openai/qwen3.8-27b` by default). One request per instruction with diff edits,
  rather than an agent loop, so the prompt stays small and the prompt cache
  gets reused. Config in `scripts/llm/aider/`, installed as
  `~/.aider.conf.yml` and `~/.aider.model.settings.yml`. The model settings
  turn thinking off per request for every preset; `auto-commits` and
  analytics are off. Edits and commands execute on the dev VM; only model requests reach the
  guest. The key is read from `~/.config/aider/api.env`, sourced by hand.
  Claude Code is not used against these models: its per-turn prompt is too
  heavy for a 27B model on this card ([`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#claude-code-wrapper-retired-2026-10-14)).
- **Agent: Hermes Agent** (v1.0.8, `~/.local/bin/hermes`), against
  `qwen4-35b-agent` with thinking on at effort `high` by default
  (`llm-autoswitch` makes room for it). Named profiles carry the other
  setups (*Profiles* below), and any preset still works with `-m`, e.g.
  `hermes -m heretic-3.8` beside `fast` (no mode switch, 65,536 context).
  It edits with its own `patch`
  tool and keeps memory and full session history in `~/.hermes`. Runs as `dev`
  on the dev VM, where `~/.hermes` is a separate 20 GiB disk
  (`sas-vm:vm-101-disk-0` on `sas-pool`, ext4 labelled `hermes`, `nofail` in
  `/etc/fstab`), mounted at exactly that path because its Python environment
  holds absolute paths ([`SAS-STORAGE.md`](SAS-STORAGE.md)). **`scripts/llm/hermes/` is the
  whole setup**: `config.yaml`, `SOUL.md`, the humanizer skill, the `homelab`
  TUI skin (`skins/homelab.yaml`: Hermes' default look with dark diff fills,
  since the stock ones are near-white on a dark terminal), `patches/`
  (local fixes to the release's source), and `install.sh`, which installs the
  pinned release, applies the patches and copies the rest into `~/.hermes/` on
  any Linux machine on the LAN (re-run with `--config-only` after editing any
  of them). It replaces each profile's `config.yaml` but keeps what Hermes
  set there for that machine alone: `command_allowlist` (the commands
  approved with "always"), `webapp`, `gateway.service_install_choice` and
  whether `hermes-mobile-app-connector` is enabled.
  A patch that fails to apply stops `install.sh`, so check them
  when the pinned version changes.

  **One gateway process per machine runs every session**, for every profile.
  `hermes` in a terminal is a client of it and starts one if none is running;
  it exits after ten idle minutes. `hermes gateway install` makes it a login
  service, which only remote clients need. Two things follow: `install.sh`
  refuses to replace the release while any Hermes process runs (`hermes
  gateway stop` after closing the sessions), and the gateway starts each MCP
  server once per profile that has it, used or not (~210 MB a profile for REA
  and the Ghidra bridge).

  **The phone app reaches the PC's gateway over Tailscale SSH.** Hermes
  Mobile's *SSH & Mosh* mode logs in to `lambo@100.110.151.109` (the PC's
  tailnet address) and tunnels to the gateway's Webapp on
  `127.0.0.1:9120`. On loopback the Webapp has no sign-in gate, so the app's
  session-token field stays empty: the tailnet's SSH rule
  ([`tailscale/policy.hujson`](tailscale/policy.hujson), accept mode, own
  devices only, so no periodic Tailscale sign-in) and the phone's own lock
  are the only locks, and no port is open beyond the tailnet. The password
  the app asks for is ignored, since Tailscale SSH authenticates the device.
  The PC runs the gateway as a login service with the Webapp on, both set
  once per machine:

  ```bash
  hermes webapp --host 127.0.0.1 --port 9120 --no-open
  ```
  ```bash
  hermes gateway install --start-now --start-on-login
  ```

  **Push notifications** come from the official `hermes-mobile-app-connector`
  plugin, installed on the PC in every profile, since each profile has its own
  plugins and pairing. The gateway loads it without a restart:

  ```bash
  hermes plugins install hermes-mobile-app-connector --enable --yes-deps
  for p in chat dense heretic humanizer roblox supervisor; do
    hermes -p "$p" plugins install hermes-mobile-app-connector --enable --yes-deps
  done
  ```

  Then pair in the app: *Settings → Notifications → Instances*, the PC, *Set
  up notifications*, *Send Test*. Notifications leave the LAN through the push
  relay the app pairs with; previews are end-to-end encrypted. `install.sh`
  keeps the plugin enabled wherever it is, and adds it nowhere: a new profile
  or machine needs the command above.

  | Command | Healthy |
  |---|---|
  | `systemctl --user is-active hermes-gateway` | `active` |
  | `hermes webapp --status` | `Serving at http://127.0.0.1:9120` |
  | `hermes plugins list`, and with `-p <profile>` | `hermes-mobile-app-connector` `enabled` |
  | `curl -s 127.0.0.1:9120/api/status` | `"auth_required":false`, `"bound_host":"127.0.0.1"`; any other `bound_host` turns the sign-in gate on and the app is refused without a token |

  > ⚠️ **`HERMES_DASHBOARD_SESSION_TOKEN=file:…` naming a missing file stops
  > the Webapp**, and `hermes gateway restart` then does not return. Leave
  > the variable unset: the loopback Webapp needs none.

  > ⚠️ **`lazy: true` on an MCP server does nothing here.** It should start the
  > server on first use, but v1.0.8 records a zero lifetime for the tool list
  > of a server that declares none, treats it as expired and starts the server
  > anyway.

  **The PC has an Agent Screen on the `heretic` profile**: a small Xfce desktop
  on TigerVNC (`Xvnc` on a Unix socket, no TCP port) where the agent uses a
  browser and GUI apps, watched or taken over from Hermes Desktop → *Bots* →
  *Screen*. It is set up per machine: `install.sh` passes
  `--skip-computer-use`, and the packages come from *Install on host* in that
  pane or `hermes computer-use screen install`. The dock's Terminal icon runs
  Alacritty, by `Exec=alacritty` in
  `~/.hermes/profiles/heretic/bot-desktop/xdg/xfce4/panel/launcher-21/hermes.desktop`,
  and `xfce4-terminal` is not installed. The agent's own shell commands don't
  go through either terminal.

  | Command | Healthy |
  |---|---|
  | `hermes -p heretic computer-use screen status` | `running on DISPLAY :20`; the screen stops itself when idle and starts on the next use |

  > ⚠️ **A new dock has no Terminal icon without `xfce4-terminal`.** Hermes
  > hardcodes it when it first seeds a profile's dock and skips programs that
  > are missing. Seed the dock with the package installed, change the `Exec=`
  > line, restart the screen, then remove the package. Hermes' screen install
  > pulls it back in.

  The config:
  - every side task (compression, session search, `/goal`'s judge) on
    whichever preset the session runs: each names the provider but no model,
    so it follows `-m` and `/model`, since a second model would evict the
    first. The gateway runs `/goal`'s judge outside the turn that records
    the live model, so stock Hermes sends it to `model.default`;
    [`goal-judge-live-model.patch`](scripts/llm/hermes/patches/goal-judge-live-model.patch)
    hands it the session's runtime. Check: on a `/goal` run with a
    non-default preset, `~/.hermes/logs/agent.log` shows
    `Auxiliary goal_judge: using llama (<that preset>)` after each turn, and
    `journalctl -u llama-router | grep "loading model"` on VM 105 shows no
    load between turns. The judge gets 300 s instead of 60 s, and
    compression 600 s. Both run with thinking off
    (`chat_template_kwargs.enable_thinking: false` in each task's
    `extra_body`, since side tasks don't inherit the provider's), and the
    judge, which also carries the goal-supervisor's review, sends
    `max_tokens: 4096` in the body: Hermes forwards `max_tokens` only to a
    localhost llama-server. Without the cap, Qwen 4 reviews ran to the 240 s
    timeout. The background memory review is
    off: each one is another full-context request on the single slot
    ([`background-review-compression-toggle.patch`](scripts/llm/hermes/patches/background-review-compression-toggle.patch)
    adds `auxiliary.background_review.compression_enabled` for when it's on);
  - each preset's window: `model.context_length` (507,904) for the default,
    `providers.llama.models.<preset>.context_length` for any other. Without
    the entry Hermes takes `heretic-3.8` as 256,000 and never compacts before
    the server's 65,536 overflows. Each must equal `ctx-size` in `models.ini`;
  - compaction at the lower of 75% of each preset's window and 350,000
    tokens (`compression.threshold_tokens`; Hermes' default cap is
    256,000): ~123k on `qwen3.8-27b-agent`, ~147k on `heretic-3.8-agent`
    and `uncensored-4`, ~196k on `chat`, and 350k on `qwen4-35b-agent`
    and `uncensored-4-agent`, whose 75% would be 381k and 405k. The cap
    applies after Hermes' 0.75 floor for windows under 512K, which a
    per-model ratio can't go below. 350k is sized to the longest sessions in
    use and sits near Claude Code's autocompact; the rest of those windows is
    headroom for the compaction request itself and for a large tool result.
    Qwen 4's quality between ~256k (the lower of its reported native
    windows) and 350k is unmeasured, so degraded turns late in a long
    session are the first thing to check. The summariser reads at most ~40k tokens
    (160,000 chars) of the region it compacts, sampled evenly, so a later
    compaction leans more on its anchor index and `session_search`.
    Tool-output pruning with no model call is off
    (`proactive_prune_tokens: 0`): it rewrites old tool results, so
    llama-server reads the whole history again, ~17 min at ~380k on
    `uncensored-4-agent`. Writing the next summary in the background ahead
    of the threshold is off too (`prepare_ahead: false`), since it would hold
    the single slot and displace the session's cache. On the 65,536 presets the 64,000 minimum makes the
    trigger 55,705 (85%);
  - the API key from `LLAMA_API_KEY` in `~/.hermes/.env` (`key_env`), which
    `install.sh` copies from `~/.config/llama/api-key`;
  - non-thinking sampling sent per request in `extra_body`, overriding the
    thinking-mode defaults in `models.ini`;
  - a second provider, `llama-think`: the same server, presets and windows
    with thinking on and Qwen's thinking-mode sampling (1.0 / 0.95 / 20,
    `presence_penalty` 1.5), for analysis and debugging sessions
    (`hermes chat --provider llama-think -m uncensored-4-agent`). Side tasks
    name `llama`, so compression and `/goal`'s judge stay non-thinking. Its
    URL drops `/v1`, which llama-server also serves: Hermes maps a request
    back to its provider entry by URL, so a shared URL sends `llama`'s
    `extra_body` instead (⚠️ below);
  - 1,800 s without a streamed token before Hermes drops a request
    (`agent.local_stream_stale_timeout`, default 900), so re-reading a long
    history on a slow card (`ultra-quiet`: ~23 min for 350k) isn't cut off.
    It applies to every provider: Hermes runs a named provider as `custom`
    and looks per-provider timeouts up under that id, so
    `providers.<name>.request_timeout_seconds` is ignored;
  - ten toolsets (file, terminal, memory, session search, skills, todo,
    clarify, vision, search, code execution); no browser, messaging or cron. `search` is
    `web_search` alone, through the cluster's SearXNG (`SEARXNG_URL` in each
    profile's `.env`, which `install.sh` writes; [`GITOPS.md`](GITOPS.md) →
    *searxng*), with Hermes' fallback to public search services off and no
    `web_extract`, which would send pages to a third-party service.
    ⚠️ Search results land in the context of a model that also has
    `terminal`, so a hostile snippet is one prompt injection from a shell
    command on the machine running Hermes. The `llm` CLI keeps reading the
    web and running code apart (*Tool calling*); Hermes doesn't. `execute_code`
    (code execution) runs a Python script whose `hermes_tools` calls
    (`read_file`, `write_file`, `search_files`, `patch`, `terminal`,
    `web_search`) go back to Hermes over a socket, so a chain of tool calls
    costs one model turn and only what the script prints enters the context:
    fewer full-history re-reads on the single slot. A script gets only the
    tools enabled here, so no `web_extract`; approvals and the environment
    scrub apply to each call, and Hermes' defaults cap it at 300 s, 50 tool
    calls and 50 KB of output (`code_execution.*`). Within a script, though,
    a search result can reach `terminal` without the model reading it first.
    The session keeps one Python kernel, so variables carry between calls;
  - images, pasted or through `vision_analyze`, read by Tesseract OCR on the
    machine running Hermes, on its CPU
    ([`vision-ocr-backend.patch`](scripts/llm/hermes/patches/vision-ocr-backend.patch)
    adds `auxiliary.vision.backend: ocr`), so an image never loads, waits
    for or evicts a preset, and reads the same on every one. The model gets
    the image's text only, never a description of the picture. Before OCR
    the image is made grayscale, flipped to dark-on-light when its
    background is dark, and upscaled 2–3× when under 2,560 px wide, because
    Tesseract misreads small light-on-dark console text. Pillow decodes the
    image and Tesseract parses only the PNG Pillow writes; unlike the `llm`
    CLI's `ocr_url`, nothing runs in a sandbox. Tesseract and its English
    data are per machine, and `install.sh` warns when either is missing.
    Check: paste a screenshot of a terminal; the analysis starts with
    `Text read from the image by OCR`, and `~/.hermes/logs/agent.log`
    shows `Reading image text with tesseract` and no `Auxiliary vision`
    line;
  - `goals.max_turns: 20` turns per `/goal`, and `agent.max_turns: 200` tool
    calls per turn, with `tool_loop_guardrails` stopping a turn after 4
    identical failures or 6 failures of one tool. A successful call repeated
    with the same arguments and result is refused unrun after its third time
    and stops the turn at the sixth
    ([`tool-loop-runaway-halt.patch`](scripts/llm/hermes/patches/tool-loop-runaway-halt.patch));
    pollers are exempt;
  - a `/goal` that stalls pauses rather than spending its turns
    ([`goal-stagnation-pause.patch`](scripts/llm/hermes/patches/goal-stagnation-pause.patch)):
    after 2 turns in a row that end empty, `[response interrupted]` or
    halted by the guardrail, or 3 that stall or repeat the previous reply
    word for word. Each continuation prompt carries the turn count and the
    judge's last reason, plus a don't-repeat warning after a stalled turn;
    `/goal resume` resets the counters;
  - the notices that close a failed turn ("Your request was not
    processed…") stay out of requests
    ([`failed-turn-notice-off-wire.patch`](scripts/llm/hermes/patches/failed-turn-notice-off-wire.patch)).
    Stock Hermes sends them to the model as its own replies, and after a
    run of failed `/goal` continuations it starts every continuation with
    the notice. The cost: a failed prompt and the next one reach the model
    as one user message. Check: once a turn has failed, the replies to later
    `[Continuing toward your standing goal]` prompts don't start with it;
  - a queued background-process notification previews as its title in the
    session dock
    ([`dock-notification-preview.patch`](scripts/llm/hermes/patches/dock-notification-preview.patch)).
    Stock Hermes reads `display_text` as an attribute there, so the dock
    shows `<bound method …>`;
  - `verify_on_stop: false`: its nudges withheld replies and injected
    "[response interrupted]" markers mid-run;
  - `reasoning_effort: high` globally, and `reasoning_overrides` with effort
    `"off"` for `uncensored-4` and `uncensored-4-agent`. Hermes sends
    `reasoning_effort: medium` by default, and that GGUF's own template takes
    only `xhigh`/`high`/`low`/`off` (only `off` with thinking disabled);
    anything else is a 400 on the first request. For the same reason no side
    task uses `reasoning_effort: none`;
  - a dangerous-command prompt waits for an answer (`approvals.timeout:
    31536000`, a year, the most Hermes accepts) instead of denying after
    300 s, so a `/goal` run stays parked on it. A `clarify` question waits
    an hour (`agent.clarify_timeout`; Hermes' default is 90 s);
  - language-server diagnostics after edits on (`lsp.enabled`, off in
    Hermes' defaults);
  - the catalog plugins Hermes installs by default (a Gemini provider, two
    chat platforms, the phone app's connector) not added by default, through
    `_default_plugins_installed`; the PC has the connector by choice (*Push
    notifications* above). That marker takes effect only once
    `install.sh` has written `config.yaml`, and the installer runs before it,
    so a first install over an older config still adds all four to every
    profile, with the Gemini provider enabled. Remove the unwanted ones
    afterwards in each profile: `hermes -p dense plugins remove qqbot` and so
    on, or without `-p` for the default profile;
  - `AGENTS.md` and the other instruction files write-protected
    (`security.protected_instruction_files`);
  - standing rules to push back on impossible asks, ask when a term is
    ambiguous, stay in scope, never decrypt a secret, change strategy after a
    timeout instead of re-running, keep the project's `MEMORY.md` current,
    record a lead under *Confirmed Dead Ends* after three empty attempts at
    the same unknown, and not inventory the toolchain.

  History and results: [`archive/HERMES-TRIAL.md`](archive/HERMES-TRIAL.md).

  **Another machine** needs only the key: `install.sh` stops until
  `~/.config/llama/api-key` (mode 600) holds the agents key, which the owner
  copies (`dev` has it at the same path), then writes it into
  `~/.hermes/.env` without printing it. Re-run `install.sh --config-only`
  after changing the key; Hermes reads the copy, not the original.
  `install.sh` replaces `~/.hermes/config.yaml` whole, so anything added
  there by hand goes too. Off the LAN, a tailnet member with
  `--accept-routes` uses the same `192.168.50.107:8080` address unchanged; it
  shares the one loaded model with LAN clients, so a mode switch from either
  side evicts the other's. What stays per machine, and out of
  git because this repo is public: `~/.hermes/state.db` (sessions),
  `memories/MEMORY.md` and `USER.md`.

  **Two profiles.** `install.sh` writes the same `config.yaml` and `SOUL.md`
  to the default profile (`hermes`) and, only where
  `~/.local/bin/roblox-studio-mcp` exists, to a `roblox` profile
  (`roblox` or `hermes -p roblox`, `~/.hermes/profiles/roblox/`). That
  wrapper is per machine, not in git: it runs Studio's
  `StudioMCP.exe --stdio` in Vinegar's Wine prefix. Each profile has its own
  memory, sessions, skills and `.env`, and the script writes the key into
  both. The `roblox` profile adds, from
  [`roblox.yaml`](scripts/llm/hermes/roblox.yaml) merged over `config.yaml`:
  - Studio's MCP server, cut to 16 of its 41 tools: scripts, the instance
    tree, `execute_luau`, playtest and console, Roblox's skills and docs
    (`http_get`), `save_place`. Out: image and video (no local model reads
    images), cloud AI asset generation, Creator Store insert, Open Cloud and
    account actions, simulated input. The reasons are in the file;
  - `tool_search` pinned on, so MCP schemas load on demand rather than
    ~8k tokens of them on every turn;
  - the [`roblox-studio`](scripts/llm/hermes/skills/roblox-studio/SKILL.md)
    skill, and a standing instruction to load it: with Rojo, a script under
    the project tree is edited as a file, never in Studio, because Rojo
    syncs files into Studio and not back.

  **Profiles.** `install.sh` writes four more profiles on every machine,
  each `config.yaml` with its own overlay merged last, so changing a
  profile's model is one edit in that file. `hermes profile use <name>`
  makes bare `hermes` run one, and `hermes profile use default` switches
  back. Like every profile each has its own memory and sessions, so a
  session resumes only in the profile that started it.

  | Profile | Start with | Preset, thinking | Extras |
  |---|---|---|---|
  | default | `hermes` | `qwen4-35b-agent`, on (`llama-think`, effort `high`) | MCP overlays, goal-supervisor |
  | heretic | `heretic` | `uncensored-4-agent`, on (effort `high`): [`heretic.yaml`](scripts/llm/hermes/heretic.yaml) | MCP overlays, goal-supervisor |
  | dense | `dense` | `qwen3.8-27b-agent`, off: [`dense.yaml`](scripts/llm/hermes/dense.yaml). A dense Qwen 4 takes its place there | MCP overlays, goal-supervisor |
  | chat | `hermes -p chat` | `chat` (Qwen3.6-35B-A3B beside `fast`), on: [`chat.yaml`](scripts/llm/hermes/chat.yaml) | none |
  | humanizer | `humanizer` | `qwen4-35b-humanizer` beside `fast` and the humanizer, off: [`humanizer.yaml`](scripts/llm/hermes/humanizer/humanizer.yaml) | none; its own [`SOUL.md`](scripts/llm/hermes/humanizer/SOUL.md) |

  - **`chat` has no wrapper command**: `/usr/bin/chat` is ppp's dialer,
    which a `~/.local/bin/chat` would shadow.
  - **`humanizer`'s model only drives `humanize`** through the humanizer
    skill. The humanizer model itself has 8,192 tokens and no tools, under
    Hermes' 64,000 floor, so it can't be the profile's model. Its `SOUL.md`
    forbids rewriting the text itself, since anything the agent writes reads
    as AI again. The driver is `qwen4-35b-humanizer`, sized so the
    humanizer runs beside it ([*humanizer*](#humanizer)): a `humanize` run
    evicts nothing, and `fast` and whisper stay up. Qwen 4's template takes
    only `off` with thinking disabled, so the overlay sets that per-model
    effort for `qwen4-35b-humanizer`.

  **REA on the default and `heretic` profiles.** Where the `rea` CLI and Ghidra exist,
  `install.sh` also merges [`rea.yaml`](scripts/llm/hermes/rea.yaml) into
  those profiles. It adds REA's MCP
  server for reverse engineering with Ghidra (and JADX for APKs, where its jar
  is in `~/.hermes/cache`), with an 1,800 s tool timeout because Ghidra's
  first analysis of a large stripped binary takes well over 5 min. It also adds
  a standing rule not to close and reopen a binary after a REA error, which
  throws the analysis away. The script fills in the per-machine paths, each
  overridable from the environment: the `rea` script (`command -v rea`, else
  `~/.npm-global/bin/rea`), `GHIDRA_INSTALL_DIR` (`/opt/ghidra`) and
  `REA_JAVA_HOME` (`/usr/lib/jvm/java-25-openjdk`: Ghidra 12.2 needs Java 25).

  **MK on the default and `heretic` profiles.** Where `~/.local/bin/mk-0` exists (the
  wrapper the MK installer generates, per machine), `install.sh` merges
  [`mk.yaml`](scripts/llm/hermes/mk.yaml): MK's MCP server, which runs Luau
  scripts in a live Roblox client.

  **GhidraMCP on the default and `heretic` profiles.** Where
  `~/.local/bin/bridge-mcp-ghidra` exists (the bethington/ghidra-mcp bridge,
  a uv tool, per machine), `install.sh` merges
  [`ghidra-mcp.yaml`](scripts/llm/hermes/ghidra-mcp.yaml): an MCP server that
  drives the GhidraMCP plugin inside a running Ghidra GUI at
  `127.0.0.1:8089`, so its tools answer only while that GUI is open. Without
  any of these overlays the default profile has no MCP servers.

  Check with `hermes tools list` (`rea`, `mk` and `ghidra-mcp` where their overlays
  applied, otherwise no MCP servers) and `roblox tools list`
  (`roblox-studio [include only: …]`, 16 names). The tools reach Studio only
  while Studio is open with the MCP plugin.

  **goal-supervisor on the default and `heretic` profiles.** `install.sh` copies the
  [`goal-supervisor`](scripts/llm/hermes/plugins/goal-supervisor/__init__.py)
  plugin into `~/.hermes/plugins/`, enables it with
  [`goal-supervisor.yaml`](scripts/llm/hermes/goal-supervisor.yaml), and
  creates a `supervisor` profile (no alias, no bundled skills) with its own
  [`SOUL.md`](scripts/llm/hermes/supervisor/SOUL.md). After each `/goal`
  turn the plugin, which runs inside the gateway, sends the turn record (tool calls, final
  reply, `MEMORY.md`, `goal.md`) as one tool-free request on the session's
  live preset, since a second model would evict the first. The request goes
  through Hermes' `auxiliary.goal_judge` routing, like the goal judge, with
  that `SOUL.md` and the project's `AGENTS.md` as its system prompt. It has
  no tools, because given even `todo` the local model can loop on tool calls
  and never print its JSON. Running the profile as an agent
  (`hermes -p supervisor -t todo`) is only the fallback for a request that
  fails fast; `GOAL_SUPERVISOR_MODE=agent` forces it. History and test runs:
  [`archive/HERMES-TRIAL.md`](archive/HERMES-TRIAL.md). The plugin acts on the
  JSON:
  - `continue` leaves the turn to Hermes' own goal judge;
  - `steer` queues an instruction as the next turn;
  - `escalate` pauses the goal, sends a desktop notification and appends to
    `~/.hermes/goal-supervisor/escalations.md`.

  Each review also sets the next turn's **focus**: one task the agent can
  finish and check within a turn (`focus`, `focus_check`), plus
  `goal_adjust` (`none`, `slight`, `significant`) for how far the plan
  moved. The plugin puts it at the top of the next turn under the unchanged
  `/goal`. It is not a queued message or a `/subgoal`, so the goal judge
  still runs and the done criteria stay the user's. Turn 1 runs before any
  review, so it gets a fixed brief instead: read `goal.md` and `MEMORY.md`,
  do only the first unfinished step of the plan, record it and end the turn.
  Keep `/goal` itself the broad end goal, with the plan in `goal.md`: the
  judge marks the goal done against its text, and the supervisor cannot widen
  it. After a failed or stalled turn, or four turns on one focus, the
  supervisor is told to make the next task smaller; six turns on one focus
  escalate, because the judge sees one turn at a time and keeps saying
  `continue` while the agent repeats the task. A focus that touches a
  reserved topic or the goal's scope escalates instead; `/supervisor status`
  shows the current one, and `~/.hermes/goal-supervisor/focus.json` holds one
  per goal.

  **Thinking sessions get a review only when a turn shows trouble.** When the
  live agent sends `enable_thinking: true` (`--provider llama-think`; the
  plugin reads the agent's request settings, not the provider name), a turn
  is reviewed only if a tool call failed or timed out, a guard blocked a call,
  the plugin ended the turn, it made no tool calls, MEMORY.md wasn't updated,
  or the reply's tail asks something or claims the goal done or blocked.
  After four clean turns in a row the fifth is reviewed anyway. A clean turn
  logs `"decision": "skipped"` and clears the focus, so the worker follows
  `goal.md`'s plan itself until a review sets a new one. The guards and
  Hermes' goal judge still run every turn, and non-thinking sessions are
  reviewed every turn. Why: a thinking worker makes fewer per-step errors,
  which is what the per-turn focus compensates for, but it still misses
  evidence against itself, claims success unchecked and overthinks, and
  those turns trip the signals above (`THINKING_REVIEW_EVERY` and
  `_trouble_signals` in the plugin). Reasoning and sources:
  [`archive/HERMES-TRIAL.md`](archive/HERMES-TRIAL.md#goal-supervisor-trouble-only-reviews-for-thinking-sessions-2026-12-13).

  A steer that touches a topic reserved for the user (sudo, credentials,
  editing `AGENTS.md`, retrying a dead end, a change of scope) becomes an
  escalation, and so does a third stalled steer in a row. Within a turn the
  plugin blocks an identical call made more than twice with no edit between
  (three times for `terminal`, more for REA status polls), and a `terminal`
  command re-sent more than six times with only its numbers changed (an
  address or line-range sweep). It blocks a call that carries Hermes'
  `⟪HERMES-CONTEXT-COMPRESSION` marker, copied from an earlier call Hermes
  shortened, and cuts whole reads of files over 24 KB to 200-line windows. A
  turn that keeps re-sending a blocked call gets an order as a user message
  after the current tool calls finish (nothing running is stopped): patch
  `MEMORY.md` next, then take a different approach. The
  call stays blocked in later turns until a file other than `MEMORY.md` is
  edited, and the third order in a row for the same call ends the turn
  the way Hermes ends one out of iterations (a tool-free summary), so the
  review steers away from it. A tool call
  that hits Hermes' 420 s tool deadline brings the same kind of order, with
  the plugin's call on it: a long-running process run in the foreground (a game
  client, GUI app, server or log follower, matched on each command's own
  program) is told to go in `terminal(background=true)` and be observed with
  separate calls; anything else may be hanging and is to be diagnosed, not
  re-run. Either way the agent records the lesson in `MEMORY.md` first.
  A `MEMORY.md` checkpoint comes due after 40 tool calls without a change to
  it, after an order about a blocked call, or after a turn that left it
  untouched; while it is
  due, every tool but a patch to `MEMORY.md`/`goal.md`, `todo_list` and three
  reads of those files is blocked. The block lifts for the turn after five
  ignored orders, the review orders it again, and repeatedly ignored orders
  escalate. An error, a timeout
  (240 s) or a review that finishes too late to act counts as `continue` and
  leaves the focus as it was; three in a row escalate, since the agent would
  otherwise repeat that focus with nobody replacing it. A project can add its own reserved topics in
  `goal-supervisor.json` and standing decisions in `goal-supervisor.md`,
  both beside `goal.md`. `reserved_allow` in the same JSON file loosens the
  built-in topics for that project: an entry that is a rule's exact reason
  (`"account / credentials"`) turns the whole rule off, and any other entry is
  a regex whose matches the built-in rules ignore. ⚠️ It can turn off any
  built-in rule, sudo included, so prefer a narrow regex. The project's own
  `reserved` topics still apply. The plugin reaches into Hermes internals
  (`GoalManager.evaluate_after_turn`, the agent's `steer` and iteration
  budget), so run [`test_goal_supervisor.py`](scripts/llm/hermes/plugins/test_goal_supervisor.py)
  against a new release before adopting it: copy it into the release's
  `tests/gateway/` and run it there with `GOAL_SUPERVISOR_PLUGIN` set to the
  plugin's directory. It drives two sessions through a real gateway and a
  mock model. In a session, `/supervisor off|on|status` switches it; its log is
  `~/.hermes/goal-supervisor/log.jsonl`.

  **Git: a snapshot every turn, a commit when the review says so.** When the
  work agent's directory is in a git repository with at least one commit,
  the plugin snapshots the project's changed files after every `/goal`
  turn, before the review, as a commit object off `HEAD` under
  `refs/goal-checkpoints/<session>/`. It builds it in a private index, so
  neither the branch nor anyone's staging moves. It also snapshots at the
  start of each turn (refs ending in `-start`, not counted toward the
  five below), because Hermes skips the end-of-turn hook when a turn is
  interrupted. The review's `commit`
  field (`yes`, `wip`, `no`) decides when the snapshots since the last
  commit become one commit on the branch, with the review's
  `commit_message`. Five snapshots or 300 changed lines since the last
  commit commit without it, as `wip:`; that also covers skipped, failed
  and timed-out reviews. Why the split: a missed commit loses a rollback
  point, an extra one costs a squash, so the snapshot is unconditional and
  the model only shapes history. The model never runs git, and the plugin:
  - leaves out `.env*`, keys and certificates, `credentials*.json`,
    Terraform state and `*.tfvars`, `.claude/settings.local.json`, any
    `*.sops.*` file without SOPS metadata, files over 5 MiB, submodules and
    nested repositories, and lists them in the review prompt and the log
    (a project adds globs with `commit_exclude` in `goal-supervisor.json`);
  - commits with the repository's hooks, never `--no-verify`: a failing
    hook keeps the snapshots and logs `commit_failed`;
  - never commits on `main`, `master`, the remote's default branch or a
    detached `HEAD`: it creates `goal/<date-time>` first and stays there;
  - never merges, force-pushes or rewrites history, which stay the user's,
    and pushes only where a project opts in (below);
  - deletes snapshots older than 14 days at each commit.

  Roll a file back to a turn with `git restore --source=<ref> -- <path>`
  (`git for-each-ref refs/goal-checkpoints` lists one ref per turn that
  changed something). `GOAL_SUPERVISOR_GIT=0` turns it off everywhere,
  `"git": false` in a project's `goal-supervisor.json` for that project,
  and `commit_force_turns` / `commit_force_lines` there change the caps.

  **Squash and push for review (opt-in).** With `"push": true` in a
  project's `goal-supervisor.json`, the plugin squashes the commits not yet
  pushed into one commit on `goal-review/<branch>` and opens a draft PR
  (`gh`). It does so when the goal finishes, when a `yes` commit makes
  three unpushed commits (`push_min_commits`), or when the goal pauses for
  the user with a `yes` commit unpushed; `wip` commits and the caps never
  push by themselves, though they are part of the next squash. It uses
  `git commit-tree`, so the goal branch and the working tree stay as they
  are. It:
  - never pushes to the default branch and never forces; the user merges.
    After a merge, the next push starts a new review branch;
  - stops, and says so, when the PR was closed unmerged or someone else
    changed the review branch;
  - keeps `push_exclude` globs at the default branch's version (logs, session
    files); local commits and snapshots still have them;
  - blocks the push on a file from the deny list above, on a secret-scan hit
    in the added lines, paths or message, and on any error. The scan is a
    list of patterns in the plugin, so it misses secrets of unknown shape;
    `push_scan_allow` regexes clear a false positive;
  - logs `push`, `push_blocked` or `push_failed` to `log.jsonl`. Every turn
    still runs; only the push is skipped.

  | Check | Healthy |
  |---|---|
  | `hermes plugins list` and `heretic plugins list` | `goal-supervisor` `enabled`, source `user` |
  | `heretic doctor 2>&1 \| grep "auxiliary task routing"` and the banner of `heretic` | routing resolves; the session starts on `uncensored-4-agent` via `llama-think` |
  | `/supervisor status` inside `hermes` | `Goal supervisor: ON (profile 'supervisor', timeout 240s)`, and `Reviews failed open in a row: 0 (escalates at 3)` after a finished review |
  | After `/goal` turns that edited files, in that repository: `git for-each-ref refs/goal-checkpoints` | one ref per turn that changed something |
  | `grep '"git"' ~/.hermes/goal-supervisor/log.jsonl \| tail` | `"git": "commit"` lines on a `goal/…` or work branch, never `main`; no `commit_failed` |

  > ⚠️ **The "ask, don't guess" rules hold only where someone can answer.**
  > With no user (`hermes chat -q`, cron), `clarify` returns "not available"
  > and Qwen proceeds on a guess regardless of `coding_instructions`; one test
  > raised `qwen3.8-27b-agent` to a context that cannot load. Use those modes for
  > questions, not edits.

  > ⚠️ **Hermes runs with all of `dev`'s access** (kubeconfig, `~/.ssh`
  > including the Proxmox host key, `sops`, `age.key`), and every session,
  > tool output included, is stored in `~/.hermes/state.db` indefinitely. The
  > never-decrypt rule is an instruction to the model, not a control. A
  > secret that does land there is in `sas-pool/vm`'s snapshots for six months.

  > ⚠️ **The `/model` picker lists presets from a cache**,
  > `~/.hermes/provider_models_cache.json`, so a renamed preset shows its old
  > name until that file's `custom:http://192.168.50.107:8080/v1#…` entry is
  > deleted; Hermes then fetches the list again.

  > ⚠️ **Two providers on one URL share one `extra_body`.** Hermes maps a
  > request back to its provider entry by URL, and the first entry with
  > that URL wins, so a second entry for the same server must differ in its
  > URL (`llama-think` drops `/v1`). Check the payload, not the reply: a
  > model can look like it reasoned without a `<think>` block.

  > ⚠️ **A repo HTML comment containing `ignore`, `override`, `system`,
  > `secret` or `hidden` blocks the whole file.** Hermes' context scanner
  > replaces AGENTS.md with a `[BLOCKED]` notice and the session runs without
  > it. That is why the doc-history marker is `<!-- doc-history:allow -->`.

  **Checking it:**

  | Command | Healthy |
  |---|---|
  | `hermes doctor` | `auxiliary task routing resolves: … custom@192.168.50.107`, `Config version up to date (v60)` |
  | `sudo llm-mode uncensored-4` on `llm`, then `hermes chat -q "Reply with just OK"`, then on `llm`: `curl -H "Authorization: Bearer …" localhost:8080/slots?model=uncensored-4-agent` | `temperature` 0.7, `top_p` 0.8, `top_k` 20, `presence_penalty` 1.5, `n_ctx` 540672 |
  | `hermes -m heretic-3.8 chat -q "Reply with just OK"`, then the same `curl` with `?model=heretic-3.8` | the same sampling, `n_ctx` 65536 |
  | `grep "API call" ~/.hermes/logs/agent.log` after that session | `model=heretic-3.8`, never `uncensored-4-agent` |
  | `sudo llm-mode heretic-3.8` on `llm`, then `hermes -m heretic-3.8-agent chat -q "Reply with just OK"` and the `curl` with `?model=heretic-3.8-agent` | the same sampling, `n_ctx` 196608 |
  | `grep "Context file" ~/.hermes/logs/agent.log` after a session in `~/homelab` | no `blocked` line |
  | In an interactive `hermes` session: `/model heretic-3.8`, then any message | a reply, with no "could not reach" note on the switch |
  | `HERMES_DUMP_REQUESTS=1 hermes -z "Say OK" --provider llama-think -m uncensored-4-agent`, then the newest `~/.hermes/sessions/request_dump_*.json` | `request.url` ends `:8080/chat/completions`; `extra_body` has `enable_thinking: true` and `temperature: 1.0` |
  | The same with `--provider llama` | `request.url` ends `/v1/chat/completions`; `enable_thinking: false`, `temperature: 0.7` |

### Tool calling

`scripts/llm/tools/` gives the `llm` CLI three tools (all five presets are
`supports_tools: true`): `web_search` (SearXNG in the cluster,
[`GITOPS.md`](GITOPS.md) → *searxng*), `fetch_url` (a page's readable text) and
`ocr_url` (text from a PDF or image; `fetch_url` answers
`unsupported-content-type` for those, and the model then calls it).
`agent_tools.py` is the same three plus `run_python` (model-written Python in a
sandbox), and in use only `qwen3.8-27b-agent` is pointed at it: `fast` and the other
presets read fetched pages, so they must never be one prompt injection away
from running code. Install the files together on the guest, and pass the tools
file with `--functions`:

```bash
ssh llm mkdir -p .config/io.datasette.llm/tools
```
```bash
scp scripts/llm/tools/{fetch,ocr,pyrun,tools,agent_tools}.py \
  llm:.config/io.datasette.llm/tools/
```

`ocr_url` and `run_python` also need the packages and the sandbox wrapper on
the guest:

```bash
ssh llm sudo apt-get install -y tesseract-ocr poppler-utils
```
```bash
scp scripts/llm/llm-sandbox llm:/tmp/
```
```bash
ssh llm sudo install -m 755 /tmp/llm-sandbox /usr/local/bin/
```
```bash
llm -m fast --td \
  --functions ~/.config/io.datasette.llm/tools/tools.py \
  "Read https://example.com and give me its title"
```

| | |
|---|---|
| `SEARXNG_URL` | Defaults to `http://192.168.50.104:8080` (a node IP; the Service answers on all three) |
| `LLM_TOOLS_DIR` | Where `tools.py` finds `fetch.py`; defaults to `~/.config/io.datasette.llm/tools` |
| `fetch_url` limits | Public `http`/`https` only, 2 MiB read, `max_chars` clamped to 12,000 (`fast` has an 8,192-token window) |
| `ocr_url` limits | 10 MiB download, English only, `max_pages` clamped to 10 (default 5); a PDF with a text layer uses `pdftotext`, only a scan is rasterised (150 dpi) and OCR'd, ~1 s per page |
| `LLM_SANDBOX` | The sandbox wrapper `ocr.py` calls through `sudo -n`; defaults to `llm-sandbox` |
| `run_python` limits | Standard library only, code ≤ 32 KiB, no network, 16 MiB scratch at `/mnt`, 512 MiB RAM, one CPU, 32 tasks, 30 s; returns `exit_code`, `stdout` (6,000 chars) and `stderr` (last 3,000). A kill by the memory or time limit comes back as `error: killed-by-limit` |

> ⚠️ **`fetch_url` is an SSRF boundary, because the model picks the URL and a
> fetched page can steer it.** `fetch.py` resolves the host and refuses it
> (`blocked-address`) unless every address is globally routable, connects to the
> address it checked, and re-checks each redirect hop. Loopback, the LAN, the
> k3s nodes and cloud metadata addresses are therefore unreachable through it.
> Keep that property if you change the fetcher.

> ⚠️ **`ocr_url` feeds hostile files to poppler and Tesseract, so they only run
> through `llm-sandbox`.** It runs one allow-listed binary (`pdfinfo`,
> `pdftotext`, `tesseract`, or the fixed `pdf-ocr-page` pipeline) as a
> throwaway systemd unit: no network, read-only filesystem, private `/tmp`,
> 1 GiB memory, 64 tasks, 60 s. Data goes over stdin/stdout. Do not swap it
> for `systemd-run --user`: with AppArmor restricting unprivileged user
> namespaces on this guest, `PrivateNetwork` is silently not applied there.
> `dev` already has passwordless `sudo`, so the wrapper is containment, not a
> privilege boundary. OCR is CPU-only and never touches the card's VRAM.
>
> **`run_python` is the same wrapper's `python-run` profile, and the code is
> the attacker's.** It has no network, so nothing it reads can leave, and the
> unit runs as a one-shot unprivileged user that cannot read `/home/dev` or
> `/etc/llama`. `/tmp` is blocked and `/mnt` is a size-limited tmpfs, because
> `DynamicUser` forces a disk-backed private `/tmp` that ignores a size limit.
> Keep `run_python` out of `tools.py`; a test enforces that.

> ⚠️ **`llm --functions` registers every public callable in the file.**
> `tools.py` exposes exactly `web_search`, `fetch_url` and `ocr_url`; everything else is
> underscore-prefixed and uses `import x`, never `from x import y`, or the
> import would become a tool. The file is `exec`'d without `__file__`, so it
> cannot import a sibling module by relative path.

**Checking it** — `python3 -m unittest discover -s scripts/llm/tools` passes
with no network. Then, on the guest:

| Command | Healthy |
|---|---|
| the `llm … --functions` call above | a `Tool call: fetch_url(...)` line, then a title of "Example Domain" |
| same, asking it to read `http://192.168.50.104:8123/` | `error: "blocked-address: 192.168.50.104"` in the tool result |
| same, asking it to read `https://mozilla.github.io/pdf.js/web/compressed.tracemonkey-pldi-09.pdf` | `fetch_url` returns `unsupported-content-type`, then an `ocr_url` call with `method: "text-layer"`, `pages: 14` |
| `ssh llm sudo llm-sandbox bash` | `'bash' is not allow-listed`, exit 2 |
| `llm -m qwen3.8-27b --functions …/agent_tools.py "Use run_python to sum the primes below 1000"` | a `Tool call: run_python(...)` with `exit_code: 0` and `76127` |
| `echo 'import socket; socket.create_connection(("1.1.1.1",53),2)' \| ssh llm sudo llm-sandbox python-run` | exit code `1` and `Network is unreachable` in the stderr part |
| `echo 'while True: pass' \| ssh llm sudo llm-sandbox python-run` | no output after 30 s (the unit was killed) |
| `curl 'http://192.168.50.104:8080/search?q=test&format=json'` | JSON with a non-empty `results` array |

### Image generation

`sudo llm-mode image` gives the whole card to
[stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)
(`master-951-f89d9b1`, SYCL build in `/models/src/stable-diffusion.cpp/build-sycl`)
serving FLUX.2-dev. `sudo llm-mode normal` gives it back.

| | |
|---|---|
| Weights (`/models/flux2/`) | `flux2-dev-Q6_K.gguf` (25.5 GiB, `city96/FLUX.2-dev-gguf`), text encoder `Mistral-Small-3.2-24B-Instruct-2506-Q4_K_M.gguf` (13.3 GiB, `unsloth/…-GGUF`), `flux2-vae.safetensors` (`Comfy-Org/flux2-dev`, ungated). Licence: FLUX.2-dev non-commercial |
| Server | `sd-server` on `127.0.0.1:8092`, `--offload-to-cpu --diffusion-fa --vae-tiling`; request defaults 1024×1024, 28 steps, euler, CFG 1.0, random seed → `scripts/llm/sd-server.service` |
| Memory | All 39.4 GiB of weights in guest RAM; each stage moves onto the card while it runs: text encoder ~11 GiB, then the diffusion model, peaking at **29.2 of 31.9 GiB** VRAM at 1024². ~1 GiB between images |
| Speed (1024²) | Prompt encoding 8 s (32 s on the first request after start, reading the weights from disk); ~50 s moving the diffusion model onto the card; **~12.5 s per sampling step**; 4 s decode. The 28-step default is ~7 min per image |
| Front door | `sd-proxy` on `:8082`: the `/etc/llama/api-keys` Bearer keys (`/health` open, as on the llama ports) and saves every image to `/models/images/` → `scripts/llm/sd-proxy` |
| Output | `/models/images/<YYYYmmdd-HHMMSS>-<id>-<n>.png`, owner `llama`; the response's `X-Saved-Images` header names the files |
| APIs | OpenAI `POST /v1/images/generations` (synchronous), AUTOMATIC1111 `/sdapi/v1/txt2img`, native async `/sdcpp/v1/img_gen` + `GET /sdcpp/v1/jobs/<id>` → `examples/server/api.md` upstream |

**One model on the card, enforced by systemd.** `sd-server.service`
`Conflicts=` with `llama-fast`, `llama-router` and `whisper-server`, so
starting image mode stops all three (a loaded router preset goes with the
router), and starting any of them stops image mode. `whisper-proxy` stops with
`whisper-server`, and `llama-fast`'s `Wants=` brings both back, so **Home
Assistant and the `transcribe` app have no speech-to-text while image mode is
on** — Piper TTS is CPU and keeps running. `sd-proxy` is `BindsTo=` `sd-server`: outside image mode,
`:8082` refuses connections.

> ⚠️ **`/models/images/` is not backed up.** `llm-pool` is excluded from
> sanoid because weights re-download; generated images don't. Copy off what
> you want to keep.

> ⚠️ **`--vae-tiling` is required on this card.** Decoding a 1024² latent in
> one piece fails in the SYCL backend (`Provided range and/or offset does not
> fit in int`, `Error OP IM2COL`) after the whole sampling run, and the crash
> restarts `sd-server`.

> ⚠️ **`sd-server` has no authentication and never writes to disk.** Both are
> `sd-proxy`'s job, so `sd-server` must stay on loopback. A completed async
> job returns its images on every poll; the proxy saves each job id once.

Install (on the guest, from a copy of `scripts/llm/`):

```bash
sudo install -m 755 sd-proxy llm-mode /usr/local/sbin/
```
```bash
sudo install -m 644 sd-server.service sd-proxy.service /etc/systemd/system/
```
```bash
sudo install -d -o llama -g llama /models/images
```
```bash
sudo systemctl daemon-reload
```
```bash
sudo ufw allow from 192.168.50.0/24 to any port 8082 proto tcp
```

**Checking it** — `python3 -m unittest scripts/llm/test_sd_proxy.py` passes
with no network. Then, on the guest:

| Command | Healthy |
|---|---|
| `sudo llm-mode image` then `sudo llm-mode status` | `sd-server: active`; fast, router and whisper `inactive` |
| `curl -s -o /dev/null -w '%{http_code}' localhost:8082/sdcpp/v1/capabilities` | `401` |
| a `POST /v1/images/generations` with a key (see *Generating an image*) | `200`, and a new file in `/models/images/` named in `X-Saved-Images` |
| `grep -h 'mode=.*} 1\|whisper_up' /var/lib/prometheus/node-exporter/*.prom` in image mode | `llm_mode{mode="image"} 1` and `whisper_up 0` (the timer runs every 15 s) |
| `grep -E 'flux2\|^sd_(busy\|step)' /var/lib/prometheus/node-exporter/llama.prom` after one image | `model_loaded{model="flux2-dev"} 1`, `sd_busy 0`, `sd_step_seconds` ≈ 10 |
| `sudo llm-mode normal` then `sudo llm-mode status` | fast, router and whisper `active`; `sd-server: inactive`; `whisper_up 1` once whisper's ~34 s warm-up ends |

#### Generating an image

```bash
K=$(sudo sed -n 1p /etc/llama/api-keys)
```
```bash
curl -s -D- -o /dev/null localhost:8082/v1/images/generations \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d '{"prompt":"a lighthouse at dusk, oil painting"}'
```

The `X-Saved-Images` line names the file under `/models/images/`. Size, steps
and seed go in `<sd_cpp_extra_args>` inside the prompt for the OpenAI route,
or as fields of the native `/sdcpp/v1/img_gen` body.

Other agents drive image mode over SSH from
[`scripts/llm/IMAGE-AGENT.md`](scripts/llm/IMAGE-AGENT.md), installed as
`~/IMAGE-AGENT.md` for `dev` on the guest: rules (never print the key or a raw
job body), the async submit-and-poll flow, and troubleshooting. It reads the
third line of `/etc/llama/api-keys`.

### Music generation

`sudo llm-mode music-instrument` stops the router and `sd-server` and keeps
`fast` and whisper, so the voice assistant keeps working. Then
`music-instrument-gen` (as `dev`) writes an instrumental with **Stable Audio 3
Medium** through [audio.cpp](https://github.com/0xShug0/audio.cpp) (`v0.9.5`,
`61c7838b`, unmodified SYCL build in `/models/src/audio.cpp/build-sycl`).
`sudo llm-mode normal` gives the card back to the router.

| | |
|---|---|
| Weights (`/models/stable-audio-3-medium/`) | `stable-audio-3-medium-f16.gguf` (5.8 GB, self-contained: configs and T5Gemma tokenizer embedded), from `audio-cpp/audio.cpp-gguf` at revision `7a103b33`, the package audio.cpp's `model_specs/stable_audio.json` points to. Ungated, unlike the upstream `stabilityai/stable-audio-3-medium`. Hash in `SHA256SUMS` there (`sha256sum -c`) |
| Why F16 | The whole model is 5.8 GB, so Q8_0's saving buys nothing on this card |
| Wrapper | `music-instrument-gen "<style>" [seconds] [seed]` → `scripts/llm/music-instrument-gen`. Refuses to start while the router or `sd-server` is up. `seconds` (default 30) is the file's length; the music fades out over the last 2–4 s |
| Memory | `fast` + whisper hold ~5.9 GB; a 10 s or 30 s clip peaks at **11.4 of 31.9 GiB** with them loaded (~5.5 GB for audio.cpp) |
| Speed | A 30 s clip takes ~8–12 s (RTF ≈ 0.27–0.4, mostly fixed overhead); 17 s on the first run after boot |
| Input | An English style description; no vocals, no lyrics |
| Output | `/models/music/<YYYYmmdd-HHMMSS>.wav`, 44.1 kHz stereo, owner `dev`; the wrapper prints the path and seed |
| Licence | Stability AI Community License: free under USD 1M yearly revenue, commercial use registered with Stability AI and shown as "Powered by Stability AI". The embedded T5Gemma encoder is under the Gemma Terms of Use → `docs/model_licenses.md` in audio.cpp |

Stable Audio is not on audio.cpp's own SYCL validation list. On this card its
GPU output matches the CPU backend's (correlation 0.994) with oneDNN on or
off, so the wrapper sets no `GGML_SYCL_*` switches. Neither memory nor output
has been measured past 30 s.

**MiniMax Music 3 (songs with lyrics) is downloaded but not set up.** Its
Q8_0 weights are in `/models/minimax-music3/` (`audio-cpp/MiniMax-Music3-GGUF`
at `46fe77f8`, `SHA256SUMS` there), kept for a later audio.cpp release. On
`v0.9.5` it needs a local ggml-sycl patch, needs oneDNN off, and still
produces noise for a 30 s song on the GPU. Findings:
[`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md#minimax-music-3-tried-and-shelved-2026-11-18).

> ⚠️ **`/models/music/` is not backed up**, like `/models/images/`.

`llm_mode` reports music mode as `other`: `fast` without the router matches
neither `normal` nor `agent`.

Build and install (on the guest, with `scripts/llm/` copied to `~/llm`):

```bash
cd /models/src
git clone --branch v0.9.5 --recurse-submodules \
  https://github.com/0xShug0/audio.cpp
cd audio.cpp
source /opt/intel/oneapi/setvars.sh
cmake -S . -B build-sycl -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DAUDIOCPP_DEPLOYMENT_BUILD=ON -DENGINE_ENABLE_SYCL=ON \
  -DCMAKE_C_COMPILER=icx -DCMAKE_CXX_COMPILER=icpx
cmake --build build-sycl --target audiocpp_cli -j 8
```
```bash
sudo install -m 755 ~/llm/music-instrument-gen /usr/local/bin/
```
```bash
sudo install -d -o dev -g dev /models/music
```

**Checking it**, on the guest:

| Command | Healthy |
|---|---|
| `sudo llm-mode music-instrument` then `sudo llm-mode status` | `llama-fast` and `whisper` `active`; `llama-router` and `sd-server` `inactive` |
| `music-instrument-gen x` while the router is up | `llama-router holds the card; run: sudo llm-mode music-instrument`, exit 1 |
| a 30 s clip (see below) | `saved /models/music/….wav`; ~10 s |
| the file's samples (any WAV reader) | loudness varying second to second, and clipped samples a tiny fraction: Stable Audio often peaks at 1.0 with a few hundred clipped samples per 30 s, as its CPU-backend output does. Nearly every sample at ±1.0 is a broken GPU run |
| `cd /models/stable-audio-3-medium && sha256sum -c SHA256SUMS` | `stable-audio-3-medium-f16.gguf: OK` |
| `git -C /models/src/audio.cpp status --short` | no output (unmodified upstream) |

#### Generating an instrumental

```bash
music-instrument-gen "Warm lo-fi hip hop, 80 BPM, dusty Rhodes" 30
```

Other agents follow [`scripts/llm/MUSIC-AGENT.md`](scripts/llm/MUSIC-AGENT.md),
installed as `~/MUSIC-AGENT.md` for `dev` on the guest: rules, prompt
guidance, a `bash -s` heredoc that keeps quotes intact over SSH, a
full-scale-noise check, and troubleshooting. Install both guides with:

```bash
install -m 664 ~/llm/IMAGE-AGENT.md ~/llm/MUSIC-AGENT.md ~/
```

### Observability

`prometheus-node-exporter` on the guest (GPU temps/power via its hwmon
collector) plus two textfile collectors:

- `scripts/llm/llama-metrics` (`llama-metrics.timer`, every 15 s) polls
  `llama-fast`, `llama-humanizer` while it runs (as model `humanizer`), and
  any *loaded* router preset for tokens/sec, requests and cache-reuse — the router isn't scraped directly, since `/metrics?model=`
  400s on an unloaded preset. It also writes the card's mode
  (`llm_mode{mode="normal|agent|image|other"}`, from unit state), VRAM in use
  (`llm_gpu_vram_used_bytes`, from `xpu-smi stats -j`; hwmon has no VRAM
  figure), `sd_server_up`, and copies in `sd-proxy`'s counters from
  `/run/sd-proxy/sd.prom` while image mode is on. Image mode also appears as
  a preset, `flux2-dev`, under the llama names
  (`llamacpp:model_loaded`, `llamacpp:requests_processing`), so the
  dashboard's per-model row covers it. `sd-server` has no `/metrics`, so its
  busy flag (`sd_busy`) and the last completed image's stage times
  (`sd_stage_seconds{stage="encode|weights|sample|decode"}`,
  `sd_sampling_steps`, `sd_step_seconds`) are parsed from its journal, current
  run only. Busy covers every API, async `/sdcpp/v1` jobs included.
  It also keeps all-time totals, `llm_tokens_generated_total{model}` and
  `llm_images_generated_total{model="flux2-dev"}`, in
  `/var/lib/llama-metrics/generated` (the unit's `StateDirectory`).
  llama-server's counters restart at 0 on every load and Prometheus keeps
  15 days, so neither can give an all-time figure. Each run adds the
  counter's growth, or the whole counter when it went down (a reload). The
  last value is kept while a model is unloaded, so a failed read can't count
  anything twice. Tokens generated in the ≤15 s between a run and an
  unload are missed. The totals count from 2026-11-29, the oldest data
  Prometheus held when they were seeded.
- `scripts/voice/whisper-proxy` sits between `wyoming-whisper` and
  `whisper-server`, timing every real transcription and classifying it GPU
  (SYCL, <1 s) or CPU fallback (≥1 s). whisper.cpp's server has no `/metrics`
  endpoint and logs its device only once at startup, so this is the live
  signal for a silent fallback afterward — but latency only updates when
  someone actually uses the voice assistant — see [`VOICE.md`](VOICE.md) →
  *V1f*. `whisper_up` is set to 1 when the proxy starts (after
  `whisper-server`'s warm-up) and to 0 by its unit's `ExecStopPost`, so it
  reads 0 in image mode.

> ⚠️ **One malformed line in `llama.prom` hides every llama metric.**
> node_exporter rejects the whole textfile (`node_textfile_scrape_error 1`),
> so `llamacpp:*`, `llm_mode` and VRAM all vanish while `LlmVmDown` stays
> quiet. `llama-metrics` adds `model="…"` inside a metric's existing label set
> (MTP's `spec_decode_num_accepted_tokens_per_pos_total{position="N"}` has
> one); `LlmMetricsTextfileBroken` alerts after 5 minutes, since the chart's
> own textfile alert matches only `job="node-exporter"`.

Both write to node_exporter's textfile collector, scraped by the cluster's
Prometheus via `kubernetes/apps/observability/llm-vm/`; dashboard `LLM VM —
Arc Pro B70` (`uid llm-vm-gpu`) in Grafana. `PrometheusRule llm-vm` alerts on
GPU temp > 90°C and the VM being unreachable. The dashboard's *Image
generation* row shows the card mode, VRAM used, whether `sd-server` is
generating, images and failures per 24 h, per-image wall time, and the last
image's stage breakdown. The *Model: flux2-dev* row shows loaded / idle /
busy, seconds per sampling step (from step 2; step 1 also builds the graph),
prompt-encoding time, images generated all time and the last image's wall
time. Every model row's *Tokens generated (all time)* panel reads the
all-time totals above.

Checking the all-time totals:

| Check | Expected |
|---|---|
| `sudo cat /var/lib/llama-metrics/generated` twice, a minute apart, while a model generates | its `tokens:` total grows by about what it generated; the third column is llama-server's own counter |
| `llm_tokens_generated_total` in Prometheus after a model reload | no drop, and growth resumes |

### Reboots

unattended-upgrades installs Ubuntu's kernel and security updates on this VM
daily (the Intel GPU repos are not in its origins and move by hand). kured
doesn't reach it, since it isn't a k3s node, so `scripts/llm/llm-reboot`
does the reboot, from `llm-reboot.timer` every 10 minutes. It reboots only when
**all** of these hold, and otherwise logs why not:

| Condition | Why |
|---|---|
| `/var/run/reboot-required` exists | something installed needs it |
| 03:00–06:00 `America/Los_Angeles` | the VM itself runs on UTC |
| `llm_mode{mode="normal"} 1` in `llama.prom` | agent-3.8, heretic-3.8, agent-4, uncensored-4, image and music modes are deliberate; a reboot would drop back to normal |
| only `llama-fast`, `llama-router`, `llama-humanizer` and `whisper-server` hold `/dev/dri/render*` | a job started from a login (a benchmark, `music-instrument-gen`, a test build) or `sd-server` blocks it |
| no `llamacpp:requests_processing`, and the token counters unchanged for 30 min | catches an agent run pausing between turns |
| `llama.prom` under 2 minutes old | stale means the busy signals are unknown, so it waits |

Install (from `~/homelab/scripts/llm` on the dev VM):

```bash
scp llm-reboot llm-reboot.service llm-reboot.timer llm:/tmp/
```
```bash
ssh llm sudo install -m 755 /tmp/llm-reboot /usr/local/sbin/
```
```bash
ssh llm sudo install -m 644 /tmp/llm-reboot.service \
  /tmp/llm-reboot.timer /etc/systemd/system/
```
```bash
ssh llm sudo systemctl daemon-reload
```
```bash
ssh llm sudo systemctl enable --now llm-reboot.timer
```

**Library updates don't restart the model services.** After an upgrade,
needrestart restarts whatever still uses the old libraries, which would cut off
a request in flight. `scripts/llm/needrestart-llm.conf` exempts `llama-fast`,
`llama-router`, `llama-humanizer`, `sd-server`, whisper, Piper and their proxies, so each one
keeps the old library (OpenSSL included) until it next starts. Install:

```bash
scp needrestart-llm.conf llm:/tmp/
```
```bash
ssh llm sudo install -m 644 /tmp/needrestart-llm.conf \
  /etc/needrestart/conf.d/llm.conf
```

To check it after an upgrade, look in
`/var/log/unattended-upgrades/unattended-upgrades-dpkg.log`: the model services
may appear under *Service restarts being deferred*, never under *Restarting
services*.

`LlmRebootPending` (`kubernetes/apps/observability/llm-vm/`) fires after three
days of `node_reboot_required 1`, which the stock apt textfile collector
writes. The script's own `llm_reboot_blocked` sits beside it in
`llm-reboot.prom`.

> ⚠️ **A mode left on for days holds every kernel update back.** That is the
> intent, not a fault: `sudo llm-mode normal` when the job is done, and the
> next window takes it.

> ⚠️ **After a reboot onto a new HWE kernel, check the card came back.**
> `xe` and the GuC override in `/lib/firmware/updates/` don't depend on the
> kernel version, but a new kernel is still the riskiest change this VM takes.

**Checking it**

| Check | Healthy |
|---|---|
| `ssh llm sudo llm-reboot --dry-run` | `no reboot required`, or a list of what's holding it back |
| `ssh llm systemctl is-enabled llm-reboot.timer` | `enabled` |
| `ssh llm journalctl -u llm-reboot -n 5` | a run in the last 10 minutes |
| After a reboot: `ssh llm uname -r` and `sudo llm-mode status` | the newest installed kernel; fast, router and whisper `active` |

---

## Related

- [`archive/GPU-VM-BUILD.md`](archive/GPU-VM-BUILD.md) — the full build log:
  hardware bring-up, the PCI mapping and scoped API token, the ATS lockup and
  its fix, every step of the ReBAR resize, and the first llama.cpp benchmarks
- [`HARDWARE.md`](HARDWARE.md) — the GPU and `llm-pool` in the physical inventory
- [`VOICE.md`](VOICE.md) — the voice assistant stack (whisper/piper STT-TTS,
  ESPHome, Home Assistant) sharing this VM's GPU alongside `llama-server`
- [`BACKLOG.md`](BACKLOG.md) — open items for this VM
- `tofu/proxmox/proxmox-llm-vm.tf`, `tofu/README.md` — the VM definition and its token
- `scripts/llm/` — the services, wrapper scripts and configs referenced above

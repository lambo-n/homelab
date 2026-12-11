# Adding a local model to VM 105

> 🔁 **Standing runbook.** Run the whole list every time a model is added,
> renamed, resized or removed. A model isn't done when the download finishes:
> it's done when the last step passes.

`scripts/llm/models.ini` is the list of presets. CI fails a PR that changes it
without the clients that need to know, or that adds a model service needrestart
would restart (`.github/scripts/llm-preset-check.py`).

| # | What | Where | Checked by CI |
|---|---|---|:-:|
| 1 | Download, pinned and hash-checked | `/models/gguf` on `llm` | |
| 1b | Can this llama.cpp run it? A newer build if not | `/models/src/llama.cpp-live` | |
| 2 | Decide: beside `fast` and whisper, or alone | measured on the card | |
| 3 | Router preset | `scripts/llm/models.ini` | ✓ |
| 4 | Mode, if it runs alone | `scripts/llm/llm-mode` | ✓ |
| 5 | Hermes context window | `scripts/llm/hermes/config.yaml` | ✓ |
| 6 | `llm` CLI and aider | `scripts/llm/extra-openai-models.yaml`, `scripts/llm/aider/` | ✓ |
| 7 | Grafana | automatic for router presets | |
| 8 | Docs | `GPU-VM.md` → *Router presets* | ✓ |
| 9 | Its own service, if the router can't serve it | `scripts/llm/*.service`, `needrestart-llm.conf` | ✓ |
| 10 | Install and test each client | below | |

## 1. Download

Download to a `.part` name from a pinned Hugging Face commit, compare the
SHA-256 with the one on the file's page, then rename it. Read the model card
for its sampling settings, context limit and prompt format.

## 1b. Can this llama.cpp run it?

A model on a new architecture needs a llama.cpp that knows it, and the SYCL
backend often trails CUDA for new ops. Check before sizing anything, on
`llm`:

```bash
for f in /models/gguf/*.gguf; do a=$(head -c 8192 "$f" | strings \
  | grep -A1 -m1 general.architecture | tail -1); echo "${f##*/} ${a:--}"; done
```

A later split of a multi-part GGUF prints `-`; it has no header of its own.

If `src/llama-arch.cpp` doesn't list that architecture, build a newer
llama.cpp in its own directory beside the live one. Each build lives in
`/models/src/llama.cpp-b<build number>`, and `llama-router` and `llama-fast`
run whichever one the `/models/src/llama.cpp-live` symlink points at. A build
can't be moved or rebuilt in place: its binaries find their libraries by
absolute path (`RUNPATH`), so the old one stays intact for rollback.

```bash
cd /models/src/llama.cpp && git fetch origin master
```
```bash
git worktree add --detach ../llama.cpp-new FETCH_HEAD
```
```bash
cd ../llama.cpp-new && git describe --tags
```

`v0.4.1-2222-gd3178706` is build 2223 (the count plus one): rename the
worktree to that number **before** building, as the path is baked in.

```bash
cd .. && git -C llama.cpp worktree move ../llama.cpp-new ../llama.cpp-b2223
```
```bash
cd llama.cpp-b2223 && llama-oneapi cmake -S . -B build-sycl \
  -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=icx \
  -DCMAKE_CXX_COMPILER=icpx -DGGML_SYCL=ON -DGGML_SYCL_TARGET=INTEL \
  -DGGML_SYCL_F16=ON -DGGML_SYCL_DNN=ON -DGGML_SYCL_GRAPH=ON
```
```bash
llama-oneapi cmake --build build-sycl -j 8 --target llama-server \
  llama-bench test-backend-ops
```

> ⚠️ **`-DGGML_SYCL_F16=ON` is what makes prompt processing fast.** Without
> it, the batched matrix multiplies of a prompt run about 3.5× slower (Q6_K at
> 512 tokens: 14 TFLOPS against 50; a 4,096-token prompt on the 27B: ~250
> tok/s against ~780). Before trusting a benchmark, `diff` the `GGML_*` lines
> of the new and live `build-sycl/CMakeCache.txt`: only options the new
> version added should differ.

Then, with the card free (a test that can't allocate reports a failure that
isn't one), test the ops the model's graph uses, one `-o` at a time:

```bash
llama-oneapi build-sycl/bin/test-backend-ops -b SYCL0 -o MUL_MAT_ID
```

Load the model once with `llama-server` on a spare port and read its log for
`not supported, set to disabled`: llama.cpp drops to a slower
path when a fused op has no SYCL kernel, which works but costs speed (Qwen 4's
sparse attention does this; see [`../GPU-VM.md`](../GPU-VM.md)).

Loading is not enough: **send it a first request**. A tensor type SYCL
claims but can't run (a BF16 conv kernel in `uncensored-4`'s upstream GGUF)
loads cleanly and then aborts with `GGML_ASSERT` at warm-up.
[`../scripts/llm/gguf-bf16-to-f16`](../scripts/llm/gguf-bf16-to-f16)
converts such a tensor in a copy of the file; record the copy's hash in
`/models/gguf/SHA256SUMS`.

A new build runs **every** preset and `fast`, so before it replaces the live
one, load each existing preset on it: `-agent` presets at full size, since a
llama.cpp upgrade can grow compute buffers past the ~1 GB they leave free.

**Switching the live build**, once it has passed everything above:

```bash
sudo ln -sfn llama.cpp-b2223 /models/src/llama.cpp-live
```
```bash
sudo systemctl restart llama-router llama-fast
```

Rolling back is the same two commands with the previous build's directory.
Before build 2223 that is `llama.cpp`, the `v0.4.1` build, kept as it was:

```bash
sudo ln -sfn llama.cpp /models/src/llama.cpp-live
```

## 2. Does it fit beside `fast` and whisper?

The card has 34.2 GB. With no preset loaded, this is what `fast` and whisper
hold:

```bash
ssh llm grep vram_used /var/lib/prometheus/node-exporter/llama.prom
```

The rest is for the weights, the context (KV cache) and ~1 GB spare.

- **It fits:** one preset, sized to leave that 1 GB.
- **It only fits alone**, or it's worth a longer context alone: a preset named
  `<model>-agent`, and step 4. A model can have both, as `heretic-3.8` does.

Put the base model's version in the name (`qwen3.8-27b`, `heretic-3.8`), so a
newer release gets presets beside the old ones rather than taking their names.

## 3. Preset

Add a section to `scripts/llm/models.ini` with an explicit `ctx-size` and the
card's sampling settings where they differ from `[*]`. Install it. The restart
unloads whatever preset is loaded, so check nobody is using one:

```bash
scp scripts/llm/models.ini llm:/tmp/
```
```bash
ssh llm sudo install -m 644 /tmp/models.ini /etc/llama/
```
```bash
ssh llm sudo systemctl restart llama-router
```

Load it with a real request, then read the VRAM figure from step 2 again.

## 4. Mode, for a model that runs alone

In `scripts/llm/llm-mode`, add an `unload` line for it to `normal`, and a mode
that stops `fast` (and whisper if needed) and loads it; `heretic-3.8` is the one to
copy. In `scripts/llm/llm-autoswitch`, add a branch that stops the same
services when the router loads it; without one, the script starts `fast`
beside it and its first request runs out of device memory. Install both to
`/usr/local/sbin/` and `sudo systemctl restart llm-autoswitch`.

## 5. Hermes

Add the preset under `providers.llama.models` with `context_length` equal to
`ctx-size`. Without it Hermes assumes 256,000 tokens and overflows the real
window. Then, **on every machine that runs Hermes**:

```bash
scripts/llm/hermes/install.sh --config-only
```

Hermes refuses a window under 64,000 tokens, so a smaller model can't be a
session model. If Hermes should still use it, give it a script or a skill that
calls the preset, and remember that the call evicts the model Hermes is running
on (`--models-max 1`).

## 6. `llm` CLI and aider

Add the preset to both files and install them to the paths in
[`../GPU-VM.md`](../GPU-VM.md) → *Consumers*. A model that makes no sense in
one of them goes in `EXEMPT` in the check script, with the reason.

## 7. Grafana

The *LLM VM* dashboard builds its model list from the presets the router
reports, so a new one appears after step 3 with no edit. **A model the router
doesn't serve** (image, music, speech) never appears by itself: add its metrics
to `scripts/llm/llama-metrics`, the way `flux2-dev` does it, and a row to
`kubernetes/apps/observability/llm-vm/app/dashboards/llm-vm.json` if it needs
its own panels.

## 8. Docs

Add a row to *Router presets* in `GPU-VM.md`, with the measured VRAM and speed.

## 9. A model the router can't serve

An image, music or speech model runs under its own server binary, so it gets
its own unit instead of a preset; steps 3, 5 and 6 don't apply. `sd-server`
(FLUX.2-dev) is the one to copy. Each of these knows the unit by name:

| Where | What to add |
|---|---|
| `scripts/llm/<name>.service` | `ExecStart=/usr/local/bin/llama-oneapi …`, not enabled, `Conflicts=` every unit it can't share the card with |
| `scripts/llm/llm-mode` | a mode that starts it, a line in `status`, and `normal` stopping it |
| `scripts/llm/needrestart-llm.conf` | the unit in the regex, or a library update restarts it mid-request |
| `scripts/llm/llm-reboot` | nothing if it runs alone: holding the card already blocks a reboot. If it runs in `normal` mode, add it to `ALLOWED_UNITS` and a busy signal, or it blocks every reboot |
| `scripts/llm/llama-metrics` | step 7 |
| `GPU-VM.md` | its own section: install commands, port, how to check it |

CI fails a unit that runs `llama-oneapi` and isn't in
`needrestart-llm.conf`. Install that file again after editing it:

```bash
scp scripts/llm/needrestart-llm.conf llm:/tmp/
```
```bash
ssh llm sudo install -m 644 /tmp/needrestart-llm.conf \
  /etc/needrestart/conf.d/llm.conf
```

## 10. Checking it

| Command | Healthy |
|---|---|
| `python3 .github/scripts/llm-preset-check.py` | `… presets wired in everywhere` |
| `ssh llm sudo llm-mode status` | the preset is listed |
| A real prompt through each client that has it | a sensible answer, not only a `200` |
| `llm_gpu_vram_used_bytes` with it loaded | at least ~0.7 GB below 34.2 GB |
| Grafana → *LLM VM* → *Model* | the preset is in the list, `LOADED` after a request |
| `sudo llm-mode normal` after a solo model | `llama-fast ready` |
| Its own service, after the next library update: `GPU-VM.md` → *Reboots* | under *Service restarts being deferred*, never *Restarting services* |

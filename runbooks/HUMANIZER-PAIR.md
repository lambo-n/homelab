# Installing the humanizer pair on VM 105

> 📋 **One-off runbook.** Puts `llama-humanizer.service` and the
> `qwen4-35b-humanizer` preset on VM 105 and checks them on the card. When
> every step has passed, delete this file and its `BACKLOG.md` item, and
> write the measured figures into [`../GPU-VM.md`](../GPU-VM.md) →
> *humanizer* and `scripts/llm/models.ini`.

What the pair is and how the VRAM split was sized:
[`../GPU-VM.md`](../GPU-VM.md) → *humanizer*. Until this runs, VM 105
still has the `[humanizer]` router preset, and `humanize` keeps evicting its
driver.

## 0. Before starting

The router restart in step 2 unloads whatever preset is loaded, so the card
has to be idle. On `llm`:

```bash
sudo llm-mode status
```
```bash
grep requests_processing \
  /var/lib/prometheus/node-exporter/llama.prom
```

Healthy: nobody you know of is using a preset, and every
`requests_processing` is `0`.

Work from a `~/homelab` checkout that has the change (`main` once it's
merged), and `git pull` first.

## 1. Copy the files to `llm`

On the dev VM:

```bash
cd ~/homelab/scripts/llm
```
```bash
scp models.ini llama-humanizer.service sd-server.service llm:/tmp/
```
```bash
scp llm-autoswitch llm-mode llama-metrics llm-reboot llm:/tmp/
```
```bash
scp needrestart-llm.conf extra-openai-models.yaml llm:/tmp/
```

## 2. Install them

On `llm`:

```bash
cd /tmp
```
```bash
sudo install -m 644 models.ini /etc/llama/
```
```bash
sudo install -m 644 llama-humanizer.service /etc/systemd/system/
```
```bash
sudo install -m 644 sd-server.service /etc/systemd/system/
```
```bash
sudo install -m 755 llm-autoswitch llm-mode /usr/local/sbin/
```
```bash
sudo install -m 755 llama-metrics llm-reboot /usr/local/sbin/
```
```bash
sudo install -m 644 needrestart-llm.conf \
  /etc/needrestart/conf.d/llm.conf
```
```bash
cp extra-openai-models.yaml "$(dirname "$(llm logs path)")/"
```
```bash
sudo ufw allow from 192.168.50.0/24 to any port 8083 proto tcp
```
```bash
sudo systemctl daemon-reload
```
```bash
sudo systemctl restart llm-autoswitch llama-router
```

Don't enable `llama-humanizer`: `llm-autoswitch` starts it.

## 3. Hermes

On every machine that runs Hermes (this installs `humanize` too):

```bash
cd ~/homelab && git pull
```
```bash
scripts/llm/hermes/install.sh --config-only
```

Off the LAN, `humanize` also needs the tailnet grant for `tcp:8083`
([`../tailscale/policy.hujson`](../tailscale/policy.hujson)), which CI
applies when the change merges.

## 4. Check it

On `llm`, as `dev`:

| Step | Command | Healthy |
|---|---|---|
| 1 | `llm -m qwen4-35b-humanizer "Reply with just OK"` | `OK` |
| 2 | `sudo llm-mode status` | `humanizer: active`, `mode: normal` |
| 3 | `journalctl -u llm-autoswitch -n 3` | `qwen4-35b-humanizer requested: starting llama-humanizer` |
| 4 | `echo "We leverage synergies." \| humanize -n 1` | one version in `~/humanized/`, no `loading …` line (the pair is already up) |
| 5 | the VRAM line below, after step 4 | ~1 GB free: about 33.1 GB used of 34.2 |
| 6 | `hermes -p humanizer chat -q "Humanize: We leverage synergies."` on a Hermes machine | a path under `~/humanized/`, and no eviction in `journalctl -u llama-router` |
| 7 | `llm -m qwen4-35b "Reply with just OK"`, then `journalctl -u llm-autoswitch -n 2` | `OK`; `qwen4-35b loaded: stopping llama-humanizer` |
| 8 | `sudo llm-mode status` | `humanizer: inactive` |

The VRAM line for step 5:

```bash
grep vram_used /var/lib/prometheus/node-exporter/llama.prom
```

Step 5 matters most, and only after a real run: memory is counted once
it's touched (the ⚠️ on `llm_gpu_vram_used_bytes` in `../GPU-VM.md` →
*The inference stack*). For the worst case, have
the driver read a long prompt too. Paste a few thousand words into a
`humanizer` session, since a long prompt is what copies experts up to the
card.

## 5. Tune `n-cpu-moe`

`n-cpu-moe = 27` in `[qwen4-35b-humanizer]` assumes ~600 MiB for those
expert copies. Each layer moved back onto the card costs 562 MiB (layers
24–26).

- **More than ~1.7 GB free** at step 5: lower it by one per spare 562 MiB,
  keeping ~1 GB free, for faster decoding.
- **`UR_RESULT_ERROR_OUT_OF_DEVICE_MEMORY`** in `journalctl -u llama-router`
  or `-u llama-humanizer`: raise it by one.

After each change, install `models.ini` again (steps 1–2, `models.ini`
only, then restart `llama-router`) and repeat step 5.

Optional: `--moe-cache-mib` keeps the most-used experts on the card for
decoding. The way to size it is llama.cpp's `scripts/moe-cache-tune.py`,
which needs the card to itself (llama.cpp's `docs/moe-cache.md`).

## 6. Finish

Write the measured VRAM, and the decode speed `llm` reports, into
`../GPU-VM.md` → *humanizer* (the split table and the "figures are … added
up" sentence) and into the `[qwen4-35b-humanizer]` comment in `models.ini`.
Then delete this file and its `BACKLOG.md` item.

## Rolling back

Revert the change in git, then install the reverted `models.ini`,
`sd-server.service`, the four scripts, `needrestart-llm.conf` and
`extra-openai-models.yaml` with steps 1–3. Then stop and remove the unit:

```bash
sudo systemctl stop llama-humanizer
```
```bash
sudo rm /etc/systemd/system/llama-humanizer.service
```
```bash
sudo systemctl daemon-reload
```

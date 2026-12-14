# Hardware findings — dated incidents and corrections

> 📦 **Archived 2026-10-05.** Incidents and resolved hazards recorded while
> inventorying the host. Current state: [../HARDWARE.md](../HARDWARE.md).

## 2026-09-09 — the `/mnt/sas{1,2,3}` mount hazard, resolved

> Moved from `HARDWARE.md` → *Devices* in the 2026-10-05 docs pass, as it stood.

| ~~Live hazard~~ | ✅ **Resolved 2026-09-09** — `/mnt/sas{1,2,3}` unmounted, fstab entries removed, host rebooted clean |

## 2026-09-16 — ATS passthrough lockup and the `pci=noats` fix, as first recorded

> Moved from `HARDWARE.md` → *Devices* in the 2026-10-05 docs pass, as it stood.

- 🔴 **Passthrough with ATS enabled hard-locks the host.** First `qm start 105`
  on 2026-09-16: after `vfio-pci` reset the card, VT-d Device-TLB invalidations
  to `53:00.0` timed out (`DMAR: … Invalidation Time-out Error`, `QI PRIOR:
  Device-TLB Invalidation qw0 = 0x5300530000000003`), and 45 s later
  `watchdog: CPU13: Watchdog detected hard LOCKUP`. The whole host was down until
  a power cycle. **Fixed by `pci=noats`**, verified 2026-09-16 02:16 PDT: same
  reset sequence, no Device-TLB timeouts, `ATSCtl: Enable-` with the VM running,
  and the guest booted ([`archive/GPU-VM-BUILD.md`](GPU-VM-BUILD.md) C2a). Removing that parameter
  brings the lockup back.

## 2026-12-04 — quieter PSU fans fitted

The installed PSUs have Sunon `VF40281BX-D180-S9H` fans (15.24 W) in place of
the stock Sunon `VF40281BX-Q734-S9H` (25.20 W), to cut the noise under GPU load.

On the first try the fan pins were reversed, and both PSUs logged `Failure
detected` repeatedly from 03:16 to 03:31 (35 entries). With the pins swapped
the fans ran, iDRAC was all green and nothing more was logged.

Load tests with `qwen27` generating back to back, Hot Spare on, listening at the
server:

| GPU cap | Length | Host power | Peak exhaust | PSU fans |
|---|---|---|---|---|
| 275 W (`normal`) | 5 min | 408–528 W | 44 °C | on within ~15 s and stayed on; a good bit quieter than stock, still bothersome |
| 160 W (`quiet`) | 7 min | 336–408 W | 38 °C | off apart from two blips of a few seconds |

PSU 2 slept at idle and woke as soon as the load started, then both shared it
evenly. Neither run logged a PSU fault. Both were too short to heat the PSU
housing fully: with the stock fans, a lower cap only delayed the fans under
long sustained load. So the 160 W result says they start late, not that they
never start. A longer run at each cap was not done.

## 2026-12-13 — Hot Spare and PSU fans at 160 W and 80 W

The question: with Hot Spare on, does the `quiet` profile keep the whole
system, GPU included, on one PSU? Logged with `ipmitool sdr elist` every ~5 s
(input current at 120 V, 0.2 A steps) while the owner ran load and listened.

**160 W (`quiet`), a short test until the PSU fans came on.** Idle was 192 W on
PSU 1 alone. Within ~5 s of load the host reached 336 W and PSU 2 woke; the two
then split it evenly (1.4–1.6 A each, peak 384 W). The PSU fans came on within
~25 s, with each PSU carrying ~170–190 W, no more than PSU 1 carries alone at
idle with its fan off. PSU 2 slept again ~15 s after the load stopped. Whether
one fan or both came on wasn't audible.

**80 W (the new `ultra-quiet` profile), ~25 minutes of interactive Hermes use**
on `uncensored-4-agent`, 13:13–13:39 UTC, the PSUs logged from 13:22. The host sat at 240–288 W, mostly on
PSU 1 (2.0–2.6 A). PSU 2 woke 5 times for ~25 s each (32 of 210 samples),
splitting 1.2–1.4 A each, with the host still reading 288 W. The PSU fans
never came on, including while PSU 2 was awake. Exhaust stayed at 24 °C and
the card at 47 °C. The card held 78–80 W under load (`hwmon/energy1_input`).

So PSU 2 wakes somewhere between ~288 and 336 W of host draw. Waking alone
doesn't start the fans at this load, and keeping the host below ~300 W keeps
them off for interactive use. A Dell redundancy policy of A/B Grid Redundant
was set throughout; whether it affects the wake point wasn't tested.


## 2026-12-14 — PSU fans off at 100 W

`ultra-quiet` at 80 W cost a lot of speed at long context, so the owner
tried 100 W: `sudo gpu-profile ultra-quiet 100` at 07:12 UTC, then
interactive Hermes use on `uncensored-4-agent` from 07:13 to 12:51 UTC, one
session growing from ~130k to 390k tokens of context. Listening at the
server, the PSU fans never came on.

Host power from the ACPI power meter
(`node_hwmon_power_average_watt{instance="pve"}`, every 15 s), against the
80 W run of 13 Dec (13:13–21:16 UTC, same model) on the same meter:

| GPU cap | Samples | Median | p90 | p99 | Max | Above 300 W |
|---|---|---|---|---|---|---|
| 80 W | 1,933 | 298 W | 303 W | 309 W | 315 W | 21% |
| 100 W | 1,435 | 319 W | 327 W | 336 W | 392 W | 62% |

The ACPI meter reads higher than the IPMI input current logged on 13 Dec
(240–288 W for the 80 W run), so the two aren't comparable; on the ACPI meter
the host spent most of the 100 W run inside the 288–336 W band where PSU 2
wakes, and the fans still stayed off.

Generation (`print_timing` in `journalctl -u llama-router`, requests of 100+
generated tokens, weighted by tokens), by context at the end of the request:

| Context | 80 W | 100 W | 160 W (`quiet`, 13–14 Dec) |
|---|---|---|---|
| 0–50k | 28.8 tok/s | 50.3 tok/s | 51.8 tok/s |
| 100–150k | 16.6 | 27.0 | 42.7 |
| 150–200k | 13.8 | 23.4 | 37.1 |
| 200–250k | 11.7 | 20.2 | 33.6 |
| 250–300k | 9.8 | 17.5 | 30.6 |
| 300–350k | 8.9 | 15.6 | 28.0 |
| 350–400k | 7.9 | 14.2 | 25.6 |

A least-squares fit at 100 W over 397 requests gives 18.6 ms per token plus
0.139 ms per 1,000 tokens in context, against 25 ms + 0.29 ms at 80 W.
Prompt processing on batches of 1,000+ tokens averaged 236 tok/s.

The owner made `ultra-quiet` a fixed 100 W, dropping 80 W and the cap
argument it took.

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


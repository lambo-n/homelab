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

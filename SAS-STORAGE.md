# SAS Pool Storage (`sas-pool`) — 6.85 TiB RAIDZ1 on Proxmox

This document details the architecture, ZFS pool layout, snapshot automation,
and Samba access for **`sas-pool`**, built on the three 3.84 TB Samsung SAS SSDs
on `192.168.50.101` (`pve`).

> ⚠️ **`zpool status -x` cannot detect an unimported pool — check `zpool list`
> after every host reboot.** `sas-pool` is host-native, not a PVE storage, so
> nothing owns its import the way `pvestatd` owns `archive-pool`'s. It once went
> missing for a full day while every dependant (`smbd`, `sanoid`) reported
> healthy against an absent pool. The fix — `systemctl enable zfs-import-scan` —
> is in place. Confirm all three pools (`archive-pool`, `sas-pool`,
> `llm-pool`) are present by name before trusting `/sas-pool/data` or the
> `[data]` share. Full incident record:
> [`archive/SAS-STORAGE-INCIDENT.md`](archive/SAS-STORAGE-INCIDENT.md).

---

## Architecture & Topology

### 1. The Disks

Following [`archive/SAS-RECLAIM.md`](archive/SAS-RECLAIM.md), the three Samsung PM1633a 3.84 TB
SAS SSDs were freed from ext4, wiped with `wipefs -a`, and verified healthy:

| Device | `by-id` | Serial | Size | Role |
|---|---|---|---|---|
| `sdh` | `scsi-35002538a48872950` | `S3D9NX0K803377` | 3.49 TiB | `sas-pool` `raidz1-0` member |
| `sdi` | `scsi-35002538a48872700` | `S3D9NX0K803346` | 3.49 TiB | `sas-pool` `raidz1-0` member |
| `sdj` | `scsi-35002538a48872be0` | `S3D9NX0K803418` | 3.49 TiB | `sas-pool` `raidz1-0` member |

- **Physical Block Size:** 4096 bytes (512e). Formatted with **`ashift=12`**.
- **Compression:** `zstd` (high ratio, fast transparent compression).
- **Topology:** **RAIDZ1** (1-drive parity, 2-drive data) yielding **6.85 TiB usable** capacity.

### 2. Why Native Host ZFS Instead of a TrueNAS VM

Two hardware facts about the **Dell PERC H355 Front** controller (`c3:00.0`) rule out
a TrueNAS VM:

1. **Shared Backplane Cabling:** In this Dell chassis, all 8 front drive bays
   (`sdb`–`sdj`) are cabled to the PERC H355 Front controller. This includes the
   three mirror members of `archive-pool`. Attempting PCIe passthrough of
   `c3:00.0` unbinds `archive-pool` from the hypervisor.
2. **Firmware RMRR (Reserved Memory Region Reporting):** Dell BIOS specifies an
   RMRR for the PERC controller (used by iDRAC for out-of-band management).
   Linux VFIO intentionally rejects passing through devices with active RMRR
   regions for memory isolation safety (`Firmware has requested this device have
   a 1:1 IOMMU mapping, rejecting configuring the device without a 1:1 mapping`).

**Result:** Hosting `sas-pool` directly on Proxmox VE natively provides maximum
performance, zero VM RAM overhead, uniform `sanoid` snapshot scheduling, and zero
device contention.

> ⚠️ **Unbinding the controller really did fault `archive-pool`, briefly** — it
> resilvered clean in four minutes once the drives came back, and the incident
> went unnoticed for hours only because host mail delivery was silently broken
> at the time. See [`archive/SAS-STORAGE-INCIDENT.md`](archive/SAS-STORAGE-INCIDENT.md)
> for the full account and why it argues for [`HOST-MONITORING.md`](HOST-MONITORING.md).

---

## Pool Configuration

Created with:

```bash
zpool create -o ashift=12 -O acltype=posixacl -O xattr=sa -O compression=zstd sas-pool raidz1 \
  /dev/disk/by-id/scsi-35002538a48872950 \
  /dev/disk/by-id/scsi-35002538a48872700 \
  /dev/disk/by-id/scsi-35002538a48872be0

zfs create sas-pool/data
zfs create sas-pool/vm
```

Status verification:
```
  pool: sas-pool
 state: ONLINE
config:

	NAME                        STATE     READ WRITE CKSUM
	sas-pool                    ONLINE       0     0     0
	  raidz1-0                  ONLINE       0     0     0
	    scsi-35002538a48872950  ONLINE       0     0     0
	    scsi-35002538a48872700  ONLINE       0     0     0
	    scsi-35002538a48872be0  ONLINE       0     0     0

errors: No known data errors
```

### `sas-pool/vm` — the `sas-vm` Proxmox storage

`sas-pool/vm` is registered as a Proxmox `zfspool` storage, so guests can have
disks here. It sits beside `data`, not under it, so the `[data]` share never
sees it.

| Zvol | Size | Guest | What it is |
|---|---|---|---|
| `vm-101-disk-0` | 20 GiB | `dev` (101) | `scsi1`, Hermes Agent's `~/.hermes` ([`GPU-VM.md`](GPU-VM.md) → *Consumers*) |
| `vm-106-disk-0` | 1 MiB | `win11` (106) | `efidisk0`, OVMF variables (Secure Boot keys pre-enrolled, 2023 MS cert) |
| `vm-106-disk-1` | 256 GiB | `win11` (106) | `scsi0`, the Windows system disk; `discard=on`, `ssd=1`, so trimmed blocks return to the pool |
| `vm-106-disk-2` | 4 MiB | `win11` (106) | `tpmstate0`, the vTPM 2.0 state |

Check it with `zfs list -t volume -r -o name,volsize,used sas-pool/vm`.

```bash
pvesm add zfspool sas-vm --pool sas-pool/vm --content images --sparse 1
```

> ⚠️ **VMs 101 and 106 won't start while `sas-pool` is unimported.** Proxmox
> refuses to start a guest whose disk's storage is missing, and `sas-pool` is
> host-native, so nothing but `zfs-import-scan` imports it. Check `zpool list`
> first if the dev VM or `win11` fails to start after a host reboot. Inside the
> dev VM the mount is `nofail`, so a missing disk can't hang its own boot;
> `win11` boots from the pool and has no such fallback.

> ⚠️ **Sanoid snapshots `win11`'s whole system disk.** `sas-pool/vm` is
> `recursive = yes`, so VM 106's zvols get the `archival` policy (6 monthly
> snapshots). Windows Update and pagefile churn stays pinned in those
> snapshots, so watch `usedbysnapshots` on `vm-106-disk-1`, and anything
> written to the disk can be recovered from snapshots for six months.

> ⚠️ **`win11`'s system partition is BitLocker-encrypted, deliberately** (`part3`
> of `vm-106-disk-1`, `TYPE="BitLocker"`): the VM holds proprietary work data.
> Protectors are the vTPM and a 48-digit recovery password; `manage-bde
> -status C:` reports `Protection On`. It unlocks through the vTPM in
> `vm-106-disk-2`, so:
>
> - **A whole-VM rollback needs no key**, as long as `disk-0`, `disk-1` and
>   `disk-2` come from the **same** snapshot name (sanoid's recursive snapshots
>   share one).
> - **The 48-digit recovery key is needed** whenever the vTPM and the disk don't match:
>   the system disk restored alone or into a new VM, `disk-2` lost or
>   recreated, the EFI disk, Secure Boot keys or machine type changed, and
>   possibly a Proxmox upgrade that updates OVMF. Have the key in reach before
>   any of those. The TPM protector validates through Secure Boot (PCR 7).
> - **Keep install media detached.** VM 106 boots `order=scsi0` with no `ide`
>   drives; `manage-bde` warns that a bootable CD/DVD in the boot path can stop
>   the TPM unlocking C:. Attach an ISO only while it is needed, then remove it.
> - **The recovery key (password and its ID) is in LastPass**, never in this
>   repo, on the host or on the VM's own disk. The recovery screen shows the
>   key ID; match it against the LastPass entry.
> - **Snapshots from before protection was enabled hold the volume with a clear
>   key** (Windows' "waiting for activation" state), so they are readable
>   without the recovery key until sanoid prunes them.
>
> The snapshot drill ([`runbooks/SANOID-VERIFY.md`](runbooks/SANOID-VERIFY.md))
> sees the partition header only, not the contents.

### Jellyfin — `sas-pool/data/media` and `sas-pool/jellyfin`

Two datasets back the Jellyfin workload (`GITOPS.md` → *jellyfin*), both
exported over NFS to the three k3s nodes only:

| Dataset | Mountpoint | Properties | NFS | Snapshots |
|---|---|---|---|---|
| `sas-pool/data/media` | `/sas-pool/data/media` | `recordsize=1M`, `atime=off`, **`reservation=500G`** | `ro` | `media` template: 24 hourly, 7 daily |
| `sas-pool/jellyfin` | `/sas-pool/jellyfin` | `recordsize=1M`, `atime=off` | `rw` | none — cache, transcodes and metadata images are regenerable |

- **The library is inside `[data]`**, so it appears in the share as a
  `media/` folder and the owner copies media in from any client. Being a
  child dataset doesn't change that: Samba follows the mountpoint.
- **`reservation=500G` guarantees the library at least 500 GiB** whatever
  else fills the pool. There is no quota; the pool itself is the ceiling.
- **`recordsize=1M`** suits large sequential video files (fewer, larger
  blocks; less metadata). `zstd` is inherited and costs little on
  already-compressed video.
- **Ownership:** `media` belongs to `lambo` (the Samba user) and is
  world-readable through the share's `create mask`/`directory mask`, so the
  pod's uid 1000 reads it without a matching account. `jellyfin` (and its
  `cache` and `metadata` subdirectories, which the pod's `subPath` mounts
  need to exist already) belongs to uid/gid 1000, because `root_squash` keeps
  the kubelet from creating them.
- **Moving files into the library from elsewhere in the pool costs no
  space.** `media` is its own dataset, so `cp --reflink=always` fails with
  `Invalid cross-device link` (the kernel's clone call is per-filesystem),
  but plain `cp` or `cp --reflink=auto` uses `copy_file_range`, which ZFS
  block-clones across datasets in the same pool: seconds per hundred
  gigabytes, no new data written. `zpool get bcloneused sas-pool` rising by
  the size copied confirms it cloned.
- **Copy finished files into the share; don't download into it.** Anything
  that writes at random offsets for hours, such as a torrent client, stalls
  on a desktop's SMB mount (KDE's `kio-fuse` caches and re-uploads whole
  files) and can hang the client. Download to a local disk and copy the
  finished file in.
- **The NFS rule in `host.fw` that lets the nodes reach `archive-pool`
  covers these exports too**; it is per port, not per path.

Creating them, and recreating them after a pool rebuild:
[`runbooks/JELLYFIN-STORAGE.md`](runbooks/JELLYFIN-STORAGE.md).

---

## Snapshot Protection (Sanoid)

`sas-pool/data` and `sas-pool/vm` are protected under `/etc/sanoid/sanoid.conf`
using the `archival` template:

```ini
[sas-pool/data]
	use_template = archival
	recursive = yes

[sas-pool/vm]
	use_template = archival
	recursive = yes
```

- Retention: 24 hourly / 30 daily / 6 monthly snapshots.
- **`sas-pool/data/media` overrides that** with its own `media` template
  (24 hourly / 7 daily), so a deleted film frees its space within a week
  instead of staying pinned for six months.
- Pruning and creation managed automatically by `sanoid.timer` (every 15 minutes).

---

## Remote Access (Samba)

Only one user accesses this storage. `tailscale/policy.hujson` grants
`tcp:445` on `proxmox` (`GITOPS.md` → Tailscale host), so the share is
reachable from any tailnet member through the subnet route, at home or away;
`139` (NetBIOS) is not granted and isn't needed. The grant matters at home too:
a client with `--accept-routes` sends LAN traffic through the subnet route, so
without it the share is unreachable whenever Tailscale is up.

### Samba Share Config (`/etc/samba/smb.conf`)

```ini
[data]
	comment = SAS Pool Storage
	path = /sas-pool/data
	browseable = yes
	read only = no
	guest ok = no
	valid users = lambo
	create mask = 0664
	directory mask = 0775
```

### Host Firewall (`/etc/pve/nodes/pve/host.fw`)

Proxmox VE's host firewall operates on default drop. Ports 445 (SMB) and 139 (NetBIOS)
are explicitly permitted from the LAN / Tailscale subnet `192.168.50.0/24`:

```ini
[RULES]
IN ACCEPT -source 192.168.50.0/24 -p tcp -dport 445 -log nolog # Samba SMB
IN ACCEPT -source 192.168.50.0/24 -p tcp -dport 139 -log nolog # NetBIOS SMB
```

Reloaded via `pve-firewall compile && pve-firewall restart`.

### Mounting from Clients

- **Windows:** `\\192.168.50.101\data`
- **Linux (Nemo / GNOME Files / Dolphin):** `smb://192.168.50.101/data` (Connect as Registered User)
- **macOS:** Finder -> `Cmd+K` -> `smb://192.168.50.101/data`
- **Auth:** Username `lambo`, with Samba credentials configured via `smbpasswd -a lambo`.


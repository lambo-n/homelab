# Jellyfin storage on `sas-pool` — create or recreate

> 🔁 **Standing runbook.** Run it to give Jellyfin its storage on a host that
> has none: the first deploy, or after `sas-pool` is rebuilt or restored. What
> the datasets are and why they're shaped this way is in
> [`../SAS-STORAGE.md`](../SAS-STORAGE.md) → *Jellyfin*; the workload is
> `GITOPS.md` → *jellyfin*.

Steps 1–3 run on the Proxmox host `192.168.50.101` as root and are the
owner's ([`../AGENTS.md`](../AGENTS.md) rule 3). Each one is safe to repeat:
`zfs create` fails harmlessly on a dataset that exists, and the rest set the
same state again.

Do this **before** the `media` Kustomizations reconcile. Without the exports,
the pod waits in `ContainerCreating` on the NFS mount; it starts by itself
once they exist.

## 1. Datasets

The library, inside the `[data]` share, with 500 GiB guaranteed:

```bash
zfs create -o recordsize=1M -o atime=off -o reservation=500G sas-pool/data/media
```

Cache, transcodes and metadata images, outside the share:

```bash
zfs create -o recordsize=1M -o atime=off sas-pool/jellyfin
```

## 2. Ownership

The library belongs to the Samba user, so copies over the share land:

```bash
chown lambo:lambo /sas-pool/data/media && chmod 0775 /sas-pool/data/media
```

The cache belongs to the pod's uid 1000. The `cache` and `metadata`
subdirectories must exist first, because `root_squash` stops the kubelet
from creating a `subPath`:

```bash
install -d -o 1000 -g 1000 /sas-pool/jellyfin /sas-pool/jellyfin/cache /sas-pool/jellyfin/metadata
```

## 3. NFS exports

Read-only library, read-write cache, the three k3s nodes only:

```bash
printf '%s\n' '/sas-pool/data/media 192.168.50.104(ro,sync,no_subtree_check) 192.168.50.105(ro,sync,no_subtree_check) 192.168.50.106(ro,sync,no_subtree_check)' '/sas-pool/jellyfin 192.168.50.104(rw,sync,no_subtree_check) 192.168.50.105(rw,sync,no_subtree_check) 192.168.50.106(rw,sync,no_subtree_check)' > /etc/exports.d/jellyfin.exports
```
```bash
exportfs -ra && exportfs -s | grep sas-pool
```

Six lines, one per path and node: the library `ro`, the cache `rw`. Use
`-s`, not `-v`: `-v` wraps each entry's options onto a second line, which
`grep` drops. The
`host.fw` rule that lets the nodes reach `archive-pool` over NFS covers
these too.

## 4. Snapshot policy

The `media` sanoid template and the `sas-pool/data/media` entry are in
[`../ansible/roles/sanoid/templates/sanoid.conf.j2`](../ansible/roles/sanoid/templates/sanoid.conf.j2).
From `ansible/` on the dev VM, review, then apply:

```bash
ansible-playbook site.yml --check --diff
```
```bash
ansible-playbook site.yml
```
```bash
ssh pve-hostconfig systemctl restart sanoid.timer
```

## Checking it

| Command | Healthy |
|---|---|
| `zfs get -r reservation,recordsize sas-pool/data/media sas-pool/jellyfin` (host) | `reservation 500G` on `media`; `recordsize 1M` on both |
| `zfs list -t snapshot -r sas-pool/data/media \| tail -3` (host, after an hour) | `autosnap_*_hourly` snapshots of `sas-pool/data/media` itself |
| `kubectl -n media get pvc` | `media-library` and `jellyfin-cache` `Bound` |
| `curl -s http://192.168.50.104:8096/health` | `Healthy` |
| a file copied into `media/` on the `[data]` share | appears in Jellyfin after a library scan, and plays |

# Legacy media-sort utilities

The files in `legacy/` are archived source copies recovered from the media
library. They predate the current qBittorrent-aware workflow and may rename or
delete content based on broad directory scans. Do not execute them. The local
migration manifest and hash plan are kept under the ignored `state/media-sort/`
directory; generated logs are ignored by the repository.

One local comparison helper contains a machine-specific media path and is kept
in the checkout but excluded from Git. Do not execute it.

The former workstation movie-ops tree now lives at
`state/media-sort/legacy-movie-ops/`. This local archive is already covered by
the ignored `state/media-sort/` path; current maintained tools live in
`scripts/media-sort/` and its Makefile targets.

## Media mount preflight

Before a maintained media workflow scans or changes library paths, configure
`MEDIA_MOUNT_EXPECTATIONS` to a machine-local JSON manifest. The default is
`state/media-sort/mount-expectations.json`, which is ignored and must not be
committed. Each record names an exact mountpoint and expected filesystem plus
exactly one source identity (`source` for SSHFS or `uuid` for a block device):

```json
{
  "version": 1,
  "mounts": [
    {"mountpoint": "/media/kyz/sshflashtor", "source": "user@host:/media", "filesystem": "fuse.sshfs"},
    {"mountpoint": "/media/kyz/Sea8TBG", "uuid": "00000000-0000-0000-0000-000000000000", "filesystem": "ext4"}
  ]
}
```

The example identities are placeholders. Populate the local file from verified
mount metadata; do not put credentials, host addresses, or local identities in
Git. A missing, stale, inaccessible, read-only-for-write, or identity-mismatched
mount is a hard stop for affected work. Offline media is never interpreted as
deleted content. The Indexer mount-check endpoint holds a descriptor to each
verified mount and the filesystem implementation uses descriptor-relative
paths; qB workflows preflight each exact source/destination and ask Indexer to
retain the verified mount while qB is operating. If the Indexer mount-check
service is unavailable, qB queue/move/delete operations stop rather than
falling back to an unguarded filesystem path. Library snapshots also fail
closed; they never switch to a filesystem scan when ClickHouse or the mount
preflight is unavailable.

Run the exact mount check before any media scan or inspection, download setup,
directory creation, move, delete, or inventory update. A directory and files
visible beneath a mountpoint while its expected filesystem is offline are
root-filesystem fallback data, not the media library. Do not inspect, move, or
clean that data. For writes, request write access in preflight, pin the exact
source and destination mount, and recheck it immediately before each filesystem
side effect. Pass the pin through to child tools that read media. If a mount is
missing, stale, wrong, inaccessible, or read-only for a write, skip that job
and report the mount error before doing work. Keep recovery of offline-media
fallback data in a separate, explicitly authorized recovery workflow.

Mount access is specific to the process's mount namespace. The guard reads
`/proc/self/mountinfo`, so a `MOUNT_BLOCKED` read-only result means that the
current process cannot write through its view; it does not by itself establish
that the host mount is read-only. Sandboxed processes may see a read-only view
while the host mount remains writable. Never ignore a read-only result for the
process that will perform the operation. For host media work, run the write
preflight in the same host execution context as the write, and report the
result as host state only when the preflight actually ran there.

For a symlink alias, validate the configured lexical mount when one applies and
the fully resolved target mount independently. The resolved target must itself
match a configured mount identity and access mode; keep writes pinned to that
verified target descriptor. An alias never makes an unconfigured or offline
target safe.

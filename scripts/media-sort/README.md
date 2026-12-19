# Legacy media-sort utilities

The files in `legacy/` are archived source copies recovered from the media
library. They predate the current qBittorrent-aware workflow and may rename or
delete content based on broad directory scans. Do not execute them. The local
migration manifest and hash plan are kept under the ignored `state/media-sort/`
directory; generated logs are ignored by the repository.

One local comparison helper contains a machine-specific media path and is kept
in the checkout but excluded from Git. Do not execute it.

The former workstation movie-ops tree is being relocated to
`state/media-sort/legacy-movie-ops/`. This local archive is already covered by
the ignored `state/media-sort/` path; current maintained tools live in
`scripts/media-sort/` and its Makefile targets.

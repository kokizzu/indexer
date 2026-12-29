"""Release a completed single-file qB owner after verified audio-failure recovery."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import sort_finished_qbt_current as sorter
from inspect_embedded_subtitle import check_reviewed_track, inspect_tracks
from movie_transfer import check_open_files
from review_indexed_scope import probe_metadata
from season_pair import consumers
from media_integrity_gate import inspect_cached_receipt, inspect_decode_diagnostic, stat_identity
from media_mount_guard import PinnedPaths
from subtitle_timing import inspect


def validate_pair(source, keeper, timing, receipt, failure):
    episode = re.compile(r"^(.+?[. _-]S\d{2}E\d{2,3})(?=\.|$)", re.I)
    a, b = [episode.match(p.stem) for p in (source, keeper)]
    if source.parent != keeper.parent or not a or not b or a[1].casefold() != b[1].casefold():
        raise ValueError("expected sibling encodes of the same episode")
    if receipt["full_decode"] != "pass" or not timing["sampled_alignment"] or abs(timing["keeper_delay_ms"]) > 40:
        raise ValueError("replacement lacks full playback or timing proof")
    if not any(re.search(r"^\[eac3 @ [0-9a-fx]+\] error decoding the audio block$", row["stderr_preview"], re.M)
               for row in failure["diagnostics"]):
        raise ValueError("missing E-AC-3 failure evidence")


def detach(client, digest, source, size, proof, check, approved=None):
    if not re.fullmatch("[a-f0-9]{40}", digest) or size <= 0:
        raise ValueError("expected exact hash and positive size")
    row, = client.info(digest)
    member, = client.files(digest)
    if (row["hash"] != digest or row["state"] not in {"stalledUP", "pausedUP", "stoppedUP", "queuedUP"}
            or not sorter.complete(row) or row["content_path"] != str(source)
            or row["save_path"] != str(source.parent) or row["size"] != size
            or member["name"] != source.name or member["size"] != size or member["priority"] <= 0):
        raise ValueError("not the reviewed completed single video")
    token = hashlib.sha256(json.dumps([digest, str(source), size, proof], sort_keys=True).encode()).hexdigest()
    if approved is not None:
        if token != approved:
            raise ValueError("reviewed proof changed")
        check()
        client.delete(digest, False)
        deadline = time.monotonic() + 20
        while client.info(digest):
            if time.monotonic() > deadline:
                raise TimeoutError("reconcile qB state before continuing")
            time.sleep(.25)
        check()
    return token


def retire(paths, pinned, proof, check, approved=None):
    token = hashlib.sha256(json.dumps(["retire", proof], sort_keys=True).encode()).hexdigest()
    if approved is not None and token != approved:
        raise ValueError("retirement preview changed")
    blocked = consumers(paths)
    if blocked:
        raise ValueError(f"active owners: {blocked}")
    check_open_files(set(map(str, paths)))
    check()
    if pinned.resolve(strict=True) != paths[0] or pinned.lstat().st_nlink != 1:
        raise ValueError("unexpected source alias")
    if approved is not None:
        pinned.unlink()
        if os.path.lexists(pinned):
            raise ValueError("retirement not confirmed")
    return token


def main(apply, retirement):
    source, keeper = [Path(os.environ[key]) for key in ("MEDIA_SUBTITLE_FILE", "MEDIA_AUDIT_FILE")]
    sub = keeper.with_suffix(".eng.srt")
    paths = [source, keeper, sub]
    sorter.preflight_media_paths(paths, apply)
    with PinnedPaths(paths, write=apply) as pins:
        def identities():
            pins.recheck()
            result = []
            for path in paths:
                pinned = pins.resolve(path)
                if pinned.resolve(strict=True) != path or not pinned.is_file():
                    raise ValueError("expected regular files without aliases")
                result.append(stat_identity(path, pinned.lstat()))
            return result

        before = identities()
        if not 0 < before[2][3] <= 10_000_000:
            raise ValueError("unexpected subtitle size")
        subtitle = hashlib.sha256(pins.resolve(sub).read_bytes()).hexdigest()
        if subtitle != os.environ["MEDIA_SUBTITLE_SHA256"]:
            raise ValueError("reviewed English subtitles changed")
        receipt = inspect_cached_receipt(keeper)
        failure = inspect_decode_diagnostic(source)
        timing = inspect([source, keeper])
        validate_pair(source, keeper, timing, receipt, failure)

        def check():
            if identities() != before:
                raise ValueError("file identity changed")

        check()
        proof = dict(files=before, keeper_sha256=receipt["sha256"], failed_sha256=failure["sha256"],
                     subtitle_sha256=subtitle, timing=timing)
        approved = os.environ["MEDIA_REVIEW_TOKEN"] if apply else None
        if retirement:
            if source.suffix.lower() != ".mkv" or source.parent.parent != sorter.ws_root_for(source):
                raise ValueError("expected a detached Western staging episode")
            meta, _ = probe_metadata(source, pins.resolve(source))
            if [s["codec_type"] for s in meta["streams"]] != ["video", "audio", "subtitle"]:
                raise ValueError("preserve other editions and extra tracks")
            stream = meta["streams"][2]["index"]
            # Render just the donor subtitle without probing the failed audio again.
            track, = inspect_tracks(pins.resolve(source), [stream], pass_fds=tuple(pins.fds.values()),
                                    display_path=source, rendered={})
            check_reviewed_track([stream, subtitle], track, float(meta["format"]["duration"]))
            token = retire(paths, pins.resolve(source), proof, check, approved)
            pins.recheck()
            for path, expected in zip(paths[1:], before[1:]):
                if stat_identity(path, pins.resolve(path).lstat()) != expected:
                    raise ValueError("replacement changed; reconcile before continuing")
            print(json.dumps(dict(discard=str(source), retired=apply, token=token, **proof)))
            return
        digest = os.environ["QBT_DETACH_HASH"]
        token = detach(sorter.QbtClient(), digest, source, before[0][3], proof, check, approved)
        print(json.dumps(dict(hash=digest, deleteFiles=False, detached=apply, token=token, **proof)))


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("plan", "apply", "retire-plan", "retire-apply"):
        raise SystemExit("expected [retire-]plan or [retire-]apply")
    main(sys.argv[1].endswith("apply"), sys.argv[1].startswith("retire-"))

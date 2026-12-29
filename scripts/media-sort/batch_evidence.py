"""Read-only evidence for flat anime qB duplicate plans. Never delete or move."""
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import media_integrity_gate as gate
import sort_finished_qbt_current as sorter
from review_indexed_scope import edition_probe
from western_merge_plan import annotate_indexer


def manifest(rows, expected):
    indices = [row["index"] for row in rows]
    if (len(rows) != len(expected) or not rows or sorted(indices) != list(range(len(rows)))
            or any(row["priority"] <= 0 or row["progress"] != 1 or row["size"] <= 0
                   or Path(row["name"]).name != row["name"] for row in rows)
            or {row["name"]: row["size"] for row in rows} != expected):
        raise ValueError("qB manifest differs from exact flat video selection")
    return indices


def frame(path, seconds):
    with path.open("rb") as stream:
        fd = stream.fileno()
        data = subprocess.check_output([
            "ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
            "-ss", f"{seconds:.3f}", "-protocol_whitelist", "file", "-i", f"/proc/self/fd/{fd}",
            "-map", "0:V:0", "-frames:v", "1", "-an", "-sn",
            "-vf", "scale=64:36:force_original_aspect_ratio=decrease,pad=64:36:(ow-iw)/2:(oh-ih)/2,format=gray",
            "-f", "rawvideo", "-"], pass_fds=(fd,), timeout=45)
    if len(data) != 2304:
        raise ValueError("incomplete frame")
    return data


def informative(data):
    pixels = sorted(data)
    return pixels[int(.95 * (len(data) - 1))] - pixels[int(.05 * (len(data) - 1))] >= 24


def similarity(a, b):
    n = len(a)
    x, y = sum(a) / n, sum(b) / n
    vx = sum((i - x) ** 2 for i in a) / n
    vy = sum((i - y) ** 2 for i in b) / n
    if min(vx, vy) < 40 or not informative(b):
        return 0
    cov = sum((i - x) * (j - y) for i, j in zip(a, b)) / n
    return ((2*x*y + 6.5025) * (2*cov + 58.5225)) / ((x*x + y*y + 6.5025) * (vx + vy + 58.5225))


def compare(source, keeper, duration, other):
    if not all(math.isfinite(n) and n > 30 for n in (duration, other)) or abs(duration - other) > 2:
        raise ValueError("duration mismatch")
    # Choose timestamps from the keeper alone, never by seeking a matching alternative.
    scores = []
    for fraction in (.2, .4, .6, .8):
        for delta in (0, 2, -2, 5, -5):
            at = duration * fraction + delta
            reference = frame(keeper, at)
            if informative(reference):
                break
        else:
            raise ValueError("no informative reference frame")
        scores.append((at, similarity(reference, frame(source, at))))
    values = [score for _, score in scores]
    if min(values) < .90 or sum(values) < 3.8:
        raise ValueError(f"scene mismatch {values}")
    return scores


def check_owners(client, digest, expected, paths, sources):
    client.reset_file_cache()
    row = sorter.qbt_info_by_hash(client, digest)
    if not row or not sorter.complete(row) or row["save_path"] != str(sorter.ANIME_STAGING):
        raise ValueError("batch not complete at staging root")
    indices = manifest(client.files(digest), expected)
    for managed in sorter.current_qbt_paths(client, exclude_hash=digest):
        if any(managed == path or managed in path.parents or path in managed.parents for path in paths):
            raise ValueError(f"another torrent owns {managed}")
    claims = [dict(source=str(path), destination=str(path), aliases=[]) for path in sources]
    db = sorter.REPO / "state/media-sort/progress.sqlite"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        annotate_indexer(claims, conn)
    if any(item["managed"] for item in claims):
        raise ValueError("active Indexer claim on discard")
    return indices


def identity(path, pinned):
    if path.resolve(strict=True) != path or not pinned.is_file():
        raise ValueError("unexpected file alias")
    return list(gate.stat_identity(path, pinned.stat()))


def english_digests(path, metadata, pins):
    from inspect_embedded_subtitle import inspect_tracks
    indices = [s["index"] for s in metadata["english_subtitle_streams"]]
    if not indices:
        raise ValueError("missing English tracks")
    tracks = inspect_tracks(pins.resolve(path), indices, pass_fds=tuple(pins.fds.values()), display_path=path)
    if len(tracks) != len(indices) or max(t["cue_count"] for t in tracks) < 50:
        raise ValueError("insufficient English dialogue")
    return sorted(t["srt_sha256"] for t in tracks)


def compare_remux(src, keep, pins):
    first, second = [edition_probe(path, payloads=True) for path in (src, keep)]
    if (not first["duration"] or first["duration"] != second["duration"]
            or not first["av_payload_sha256"] or first["av_payload_sha256"] != second["av_payload_sha256"]):
        raise ValueError("remux duration or payload mismatch")
    if english_digests(src, first, pins) != english_digests(keep, second, pins):
        raise ValueError("different English subtitles")


def evidence(src, keep, pins, sizes, previous, *, remux=False):
    a, b = pins.resolve(src), pins.resolve(keep)
    before = [identity(src, a), identity(keep, b)]
    if remux:
        if (src.name != keep.name or min(sizes) <= 0 or abs(sizes[0]-sizes[1]) > 1024
                or [item[3] for item in before] != sizes or before[0][1:3] == before[1][1:3]):
            raise ValueError("invalid remux pair")
    if previous and bool(previous.get("remux")) != remux:
        previous = None
    if not remux and ([item[3] for item in before] != sizes or not 0 < sizes[1] < sizes[0]):
        raise ValueError("file sizes do not match smaller keeper plan")
    if previous and previous["identity"] == before:
        return previous
    # SSHFS may recycle inodes between passes. Rebind only the same pair of bytes.
    if previous and [item[0] for item in previous["identity"]] == [str(src), str(keep)]:
        if [gate.content_hash(a), gate.content_hash(b)] == previous["sha256"]:
            if before != [identity(src, a), identity(keep, b)]:
                raise ValueError("changed during receipt refresh")
            return dict(previous, identity=before)
    receipt = gate.inspect_content_receipt(b)
    if receipt["receipt_status"] != "reusable_by_content_hash" or not any(
            not track["forced"] and not re.search("signs|songs|commentary", track["title"], re.I)
            for track in receipt["english_subtitle_streams"]):
        raise ValueError("missing keeper playback or English proof")
    other = edition_probe(src)
    if not {s["language"] for s in other["audio_streams"]} <= {s["language"] for s in receipt["audio_streams"]}:
        raise ValueError("distinct audio languages")
    durations = [float(receipt["duration"]), float(other["duration"])]
    hashes = [gate.content_hash(a), receipt["sha256"]]
    frames = []
    if hashes[0] != hashes[1]:
        if remux:
            compare_remux(src, keep, pins)
        else:
            frames = compare(a, b, *durations)
    if before != [identity(src, a), identity(keep, b)]:
        raise ValueError("changed during comparison")
    return dict(identity=before, sha256=hashes, frames=frames, keeper_source_seconds=durations, remux=remux)


def recheck_pairs(members, sources, targets, pins, proof):
    for member, src, keep in zip(members, sources, targets, strict=True):
        episode = str(member["episode"])
        current = [identity(path, pins.resolve(path)) for path in (src, keep)]
        if current != proof.get(episode, {}).get("identity"):
            raise ValueError(f"episode {episode} changed since comparison")


def review_stamp(row, proof, raw):
    return hashlib.sha256(json.dumps([row, proof], sort_keys=True).encode() + raw).hexdigest()


def require_review(client, row, receipts, stamp, pins):
    digest = row["hash"]
    proof = json.loads(sorter.read_state_payload(sorter.STATE_DIR / (digest + ".evidence-v1")) or b"{}")
    raw = sorter.read_state_payload(sorter.STATE_DIR / (digest + ".torrent"))
    if not raw or review_stamp(row, proof, raw) != stamp:
        raise ValueError("batch plan, evidence or recovery export changed; rerun preview")
    members = json.loads(row["batch_members"])
    sources = [Path(m["source"]) for m in members]
    targets = []
    by_episode = {str(r["episode"]): r for r in receipts}
    for member in members:
        episode = str(member["episode"])
        receipt = by_episode[episode]
        if "sha256" not in receipt:
            receipt["sha256"] = gate.content_hash(pins.resolve(Path(receipt["path"])))
        if proof[episode]["sha256"][1] != receipt["sha256"]:
            raise ValueError("keeper hash changed")
        targets.append(Path(receipt["path"]))
    for keeper in json.loads(row.get("batch_keeper_plan") or "[]"):
        if keeper.get("require_remux_review") and not proof[str(keeper["episode"])].get("remux"):
            raise ValueError("missing remux proof")
    expected = {m["name"]: m["size"] for m in members}
    check_owners(client, digest, expected, sources + targets, sources)
    recheck_pairs(members, sources, targets, pins, proof)
    pins.recheck()


def preview(digest):
    if not re.fullmatch("[a-f0-9]{40}", digest):
        raise ValueError("expected a single torrent hash")
    row, = sorter.result_rows_for_hash(sorter.PLAN, digest)
    if (row["action"] != "delete_qbt_duplicate" or row["status"] != "apply" or row["rename_from"]
            or row["merge_sources"] or json.loads(row["cleanup_extras"]) or json.loads(row["batch_cleanup_dirs"])):
        raise ValueError("requires an isolated duplicate plan without other edits")
    members = json.loads(row["batch_members"])
    keeper_rows = json.loads(row["batch_keeper_plan"])
    keepers = {item["episode"]: item for item in keeper_rows}
    if len(keepers) != len(keeper_rows):
        raise ValueError("duplicate keeper episode")
    expected = {m["name"]: m["size"] for m in members}
    if len(keepers) != len(members) or len(expected) != len(members) or set(keepers) != {m["episode"] for m in members}:
        raise ValueError("ambiguous episode map")
    sources = [Path(m["source"]) for m in members]
    targets = [Path(keepers[m["episode"]]["path"]) for m in members]
    paths = sources + targets
    if (len(set(paths)) != len(paths) or any(".." in p.parts for p in paths)
            or any(p.parent != sorter.ANIME_STAGING or p.name != m["name"] for p, m in zip(sources, members))
            or any(p.parent.parent != sorter.ANIME_FINAL or str(p.parent) != row["destination_dir"] for p in targets)):
        raise ValueError("expected direct staging files and one final season")
    client = sorter.QbtClient()
    key = sorter.STATE_DIR / (digest + ".evidence-v1")
    # Torrent exports may contain private tracker URLs. Never use shared state.
    db = sorter.sorter_state_db(key)
    if not db.parent.name.startswith("selected-") or db.is_symlink() or not db.is_file():
        raise ValueError("use an isolated selected- state directory")
    with db.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("expected a private, owned sorter database")
        os.fchmod(handle.fileno(), 0o600)
    proof = json.loads(sorter.read_state_payload(key) or b"{}")
    with sorter.PinnedPaths(paths) as pins:
        indices = check_owners(client, digest, expected, paths, sources)
        held = 0
        for member, src, keep in zip(members, sources, targets):
            started = time.monotonic()
            episode = member["episode"]
            sizes = [member["size"], keepers[episode]["size"]]
            try:
                result = evidence(src, keep, pins, sizes, proof.get(str(episode)),
                                  remux=keepers[episode].get("require_remux_review", False))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                held += 1
                print("HOLD", episode, exc, flush=True)
                continue
            proof[str(episode)] = result
            sorter.write_state_payload(key, json.dumps(proof).encode())
            print("PREVIEW", episode, src, sizes[0], "KEEP", keep, sizes[1],
                  f"{time.monotonic()-started:.2f}s", flush=True)
        if held:
            raise ValueError(f"{held} unresolved episode pairs")
        if indices != check_owners(client, digest, expected, paths, sources):
            raise ValueError("manifest changed")
        raw = client.req("/api/v2/torrents/export?hash=" + digest).read(16777217)
        if not raw.startswith(b"d") or not raw.endswith(b"e") or len(raw) > 16777216:
            raise ValueError("invalid torrent export")
        backup = sorter.STATE_DIR / (digest + ".torrent")
        if sorter.read_state_payload(backup) not in (None, raw):
            raise ValueError("different recovery export already exists")
        recheck_pairs(members, sources, targets, pins, proof)
        pins.recheck()
        sorter.write_state_payload(backup, raw)
        print("RECOVERY", digest, hashlib.sha256(raw).hexdigest(), "pairs", len(members))
        print("QBT_BATCH_REVIEW=" + review_stamp(row, proof, raw))


if __name__ == "__main__":
    preview(sys.argv[1])

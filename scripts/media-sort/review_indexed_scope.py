"""Check a single indexed title without decoding, mutating files or adding torrents."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import media_integrity_gate as gate
from media_mount_guard import PinnedPaths


def episodes(title, files):
    season = re.findall(r"(?i)\bS(\d{1,3})\b", title)
    if len(season) != 1:
        return "review", "No unique season; verify movie, special or series identity"
    seen = set()
    for file in files:
        matches = re.findall(r"(?i)(?<![a-z0-9])S(\d+)E(\d+)(?:v\d+)?(?=$|[ _.\[])", file.stem)
        if len(matches) != 1 or int(matches[0][0]) != int(season[0]) or re.search(
                r"(?i)E\d+(?:v\d+)?(?:\.\d{1,2}\b|[ _.-]+(?:E?\d{1,3}\b|E\d+))", file.stem):
            return "review", "Ambiguous numbering; check aliases and episode identity"
        seen.add(int(matches[0][1]))
    total = re.search(r"\[(?:[-,\d]+of)?(\d+)Ew", title)
    end = int(total[1]) if total else max(seen)
    if not 1 <= min(seen) <= max(seen) <= end <= 5000:
        return "review", "Episode outside season range; check absolute numbering"
    gaps = sorted(set(range(1, end + 1)) - seen)
    if gaps:
        return "review", "Possible gaps (verify aliases, total and qB): " + ",".join(map(str, gaps[:40]))
    if not total:
        return "review", "Contiguous so far; authoritative total unknown"
    return "completed", "Local numbering covers recorded total; not a release-count verification"


def cached_probe(original, info):
    database = gate.ROOT / "receipts.sqlite"
    if not database.is_file():
        return None
    with sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True) as db:
        hit = db.execute("""
            SELECT i.sha256,r.result FROM file_receipt_identities i JOIN receipts r ON r.hash=i.sha256
            WHERE i.path=? AND i.device=? AND i.inode=? AND i.size=? AND i.mtime_ns=? AND i.ctime_ns=?
        """, gate.stat_identity(original, info)).fetchone()
    if hit and gate.valid_cached_receipt(hit[1], hit[0], info.st_size):
        return json.loads(hit[1])["probe"]
    return None


def tracks(original, file):
    before = file.stat()
    metadata = cached_probe(original, before)
    if metadata is None:
        with file.open("rb") as stream:
            fd = stream.fileno()
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_streams",
                 "-of", "json", f"/proc/self/fd/{fd}"],
                capture_output=True, check=True, timeout=20, pass_fds=(fd,))
            metadata = json.loads(result.stdout)
    if gate.stat_identity(original, before) != gate.stat_identity(original, file.stat()):
        raise ValueError("File changed during check")
    return gate.subtitle_stream_summary(metadata)["english_subtitle_streams"]


def subtitles(scope, files):
    uncertain = []
    for file in files:
        streams = tracks(scope / file.name, file)
        if not any(not s["forced"] and not re.search(
                r"(?i)\b(signs?|songs?|forced|commentary|lyrics|karaoke)\b", s["title"]) for s in streams):
            uncertain.append(file.name)
    if uncertain:
        return "review", f"Check hardsubs, sidecars or dialogue ({len(uncertain)}/{len(files)}): {uncertain[0]}"
    return "completed", "Embedded English tracks detected on all videos"


def review(scope, lane):
    if not scope.is_absolute() or ".." in scope.parts or not re.search(r"\[[^]]*w[^]]*\]", scope.name):
        return "review", "Not a marked title directory; do not scan a library root"
    with PinnedPaths([scope]) as pins:
        path = pins.resolve(scope)
        if path.resolve(strict=True) != scope:
            return "review", "Unexpected scope alias"
        before = path.stat()
        files = []
        for item in path.iterdir():
            if item.is_symlink() or not item.is_file() or item.stat().st_dev != before.st_dev:
                return "review", "Nested or non-regular content; check scope"
            if item.suffix.lower() in {".mkv", ".mp4", ".avi", ".m4v", ".webm", ".mov", ".ts", ".wmv"}:
                files.append(item)
        if not files:
            return "review", "No recognized videos; preserve existing inventory"
        files.sort()
        if lane == "episode-coverage":
            result = episodes(scope.name, files)
        elif lane == "english-subtitles":
            result = subtitles(scope, files)
        else:
            raise ValueError("Unknown lane")
        pins.recheck()
        if gate.stat_identity(scope, before) != gate.stat_identity(scope, path.stat()):
            raise ValueError("Directory changed during check")
        return result


if __name__ == "__main__":
    if os.getenv("MEDIA_REVIEW_STDIN") == "1":
        job = json.load(sys.stdin)
        scope, lane = Path(job["Scope"]), job["Lane"]
    else:
        scope, lane = Path(os.environ["MEDIA_REVIEW_SCOPE"]), os.environ["MEDIA_REVIEW_LANE"]
    try:
        state, reason = review(scope, lane)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        state, reason = "deferred", f"Check mount, scope or probe before retry: {type(exc).__name__}"
    print(json.dumps({"state": state, "reason": reason}))

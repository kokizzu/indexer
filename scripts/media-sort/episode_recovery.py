"""Plan one episode from saved search evidence; apply only a reviewed selection."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlparse

import qbt_search_queue as search
import review_indexed_scope as review
from media_mount_guard import PinnedPaths, preflight
import sort_finished_qbt_current as sorter


UNSAFE = re.compile(r"(?i)\[error\]|https?://|(?:^|[ ._-])(?:sample|cam|hdcam|ts|batch|complete|pack|exe|msi|zip|rar)(?:[ ._-]|$)")


def episode(name, season, aliases, ranges):
    stem = Path(name).stem if Path(name).suffix.lower() in sorter.VIDEO_EXTENSIONS else name
    return review.member_number(stem, season, aliases, ranges)


def select(rows, queue, season, target, aliases, ranges):
    coverage = review.queue_coverage(queue, season, aliases, ranges, {target}, time.time())
    if coverage["state"] != "checked" or coverage["queued"] - coverage["stalled"]:
        return None
    owned = {item["hash"].lower() for item in queue}
    owners = [item for item in queue if episode(item["name"], season, aliases, ranges) == target]
    owner_hashes = {item["hash"].lower() for item in owners}
    threshold = max([0] + [max(item.get("num_complete", 0), item.get("num_seeds", 0)) for item in owners])
    choices = []
    for index, row in enumerate(rows):
        name = row.get("fileName", "")
        if UNSAFE.search(name) or episode(name, season, aliases, ranges) != target:
            continue
        url = row.get("fileUrl", "")
        try:
            digest = search._magnet_info_hash(url)
            seeds, size = int(row["nbSeeders"]), int(row["fileSize"])
            params = parse_qs(urlparse(url).query)
        except (KeyError, TypeError, ValueError):
            continue
        if len(digest) != 40 or len(params.get("xt", [])) != 1 or size <= 0:
            continue
        if digest in owned:
            if digest not in owner_hashes:
                return None  # A renamed owner may already cover the gap.
            threshold = max(threshold, seeds)
            continue
        choices.append(dict(index=index, name=name, hash=digest, seeds=seeds, size=size,
                            english_marker=bool(search.ENGLISH_MARKERS.search(name))))
    return min((c for c in choices if c["seeds"] > threshold),
               key=lambda c: (not c["english_marker"], c["size"], -c["seeds"], c["hash"]), default=None)


def recover(scope, job, target, approved=None):
    if scope.parent not in (sorter.ANIME_STAGING, sorter.EASTERN_STAGING, sorter.ws_root_for(None)):
        raise ValueError("Expected an existing staging season")
    path = search.STATE_DIR / f"{job}.json"
    if path.is_symlink() or not 0 <= time.time() - path.stat().st_mtime <= 3600:
        raise ValueError("Refresh stale search evidence")
    rows = json.loads(path.read_text())["results"]
    result = dict(scope=str(scope), search=job, episode=target)

    def match(queue, season, aliases, ranges, gaps):
        if target in gaps:
            result["candidate"] = select(rows, queue, season, target, aliases, ranges)

    writing = approved is not None
    with PinnedPaths([scope], write=writing) as pins:
        state, reason = review.review(scope, "episode-coverage", on_gaps=match)
        result.update(state=state, reason=reason)
        candidate = result.get("candidate")
        if state != "review" or not candidate:
            if writing:
                raise ValueError("No current eligible selection")
            return result
        # Bind approval to the exact season, episode, search snapshot and picked release.
        picked = rows[candidate["index"]]
        result["selection"] = hashlib.sha256(json.dumps([result, picked], sort_keys=True).encode()).hexdigest()
        if not writing:
            return result
        if approved != result["selection"]:
            raise ValueError("Selection changed; review the current plan")
        client = sorter.QbtClient()
        pins.recheck()
        preflight([scope], True)
        client.request("POST", "/api/v2/torrents/add", {
            "urls": picked["fileUrl"], "savepath": str(scope),
            "autoTMM": "false", "paused": "false", "stopped": "false",
        })
        pins.recheck()
        matches = client.info(candidate["hash"])
        if len(matches) != 1 or matches[0].get("save_path") != str(scope):
            raise ValueError("Add sent; verify exact hash and path before any retry")
        result.update(state="queued", reason=matches[0]["state"])
        return result


def main(mode):
    approved = None
    if mode == "apply":
        approved = os.environ["MEDIA_RECOVERY_SELECTION"]
    elif mode != "plan":
        raise ValueError("Expected plan or apply")
    # Serialize recovery submissions without a persistent lock file.
    fd = os.open(search.STATE_DIR, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return recover(Path(os.environ["MEDIA_REVIEW_SCOPE"]), int(os.environ["QBT_SEARCH_ID"]),
                       int(os.environ["MEDIA_EPISODE"]), approved)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1])))
    except (OSError, ValueError, RuntimeError, KeyError, sorter.QbtError) as exc:
        sys.exit(str(exc))

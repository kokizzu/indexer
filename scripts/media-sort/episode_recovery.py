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


def rank(candidate):
    return (not candidate["english_marker"], candidate["size"], -candidate["seeds"], candidate["hash"])


def segment_matches(name, season, target, aliases):
    if season != 4 or "mikejudgesbeavisandbutthead" not in aliases:
        return True
    # The library uses individual segments. S04E21 in the other order is Put Down.
    expected = {21: "courtmandatedaa", 23: "cornholiozilla"}.get(target)
    if not expected:
        return False
    return f"s04e{target}{expected}" in review.norm(name)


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
        if not isinstance(row, dict) or not isinstance(row.get("fileName"), str):
            continue
        name = row["fileName"]
        if UNSAFE.search(name) or episode(name, season, aliases, ranges) != target:
            continue
        if not segment_matches(name, season, target, aliases):
            continue
        url = row.get("fileUrl", "")
        if not isinstance(url, str):
            continue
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
    return min((c for c in choices if c["seeds"] > threshold), key=rank, default=None)


def cached_options(queue, season, aliases, ranges, gaps):
    """Read-only hints for the durable follow-up. Never search or add on worker retry."""
    if not gaps:
        return ""
    now = time.time()
    # Bound I/O and the size of the UI reason even for very long series.
    remaining = 8 * 1024 * 1024
    matches = {ep: [] for ep in sorted(gaps)[:5]}
    for path in search.STATE_DIR.glob("*.json"):
        if not path.stem.isdecimal() or path.is_symlink():
            continue
        try:
            info = path.stat()
            if not 0 <= now - info.st_mtime <= 3600 or info.st_size > remaining or not path.is_file():
                continue
            remaining -= info.st_size
            rows = json.loads(path.read_text())["results"]
        except (OSError, KeyError, ValueError, TypeError):
            continue
        if not isinstance(rows, list) or not rows:
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("fileName"), str):
                continue
            ep = episode(row["fileName"], season, aliases, ranges)
            if ep in matches:
                matches[ep].append((path.stem, row))
    # Compare all results together so a second search cannot hide a renamed
    # owner or a better seed count on the already queued release.
    best = {}
    for ep, choices in matches.items():
        if not choices:
            continue
        candidate = select([row for _, row in choices], queue, season, ep, aliases, ranges)
        if candidate:
            best[ep] = (choices[candidate["index"]][0], candidate)
    if not best:
        return "No eligible cached match; verify numbering and refresh search"
    return "Review " + "; ".join(
        f"E{ep:02}: search {job}, {item['seeds']} seeds, {item['size'] / 1048576:.1f} MiB"
        for ep, (job, item) in sorted(best.items()))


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
    if sys.argv[1:] == ["followup"]:
        review.run_followup(cached_options)
        sys.exit(0)
    try:
        print(json.dumps(main(sys.argv[1])))
    except (OSError, ValueError, RuntimeError, KeyError, sorter.QbtError) as exc:
        sys.exit(str(exc))

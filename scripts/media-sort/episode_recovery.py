"""Plan one episode from saved search evidence; apply only a reviewed selection."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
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
        if search.plugin_error(name) or UNSAFE.search(name) or episode(name, season, aliases, ranges) != target:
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
        # Installer-only ZIPs with plausible episode titles share a narrow size
        # signature. Skip automatic selection only; never delete by size.
        if 118_557_000 <= size < 118_558_000:
            continue
        # A bare MULTi tag lists no languages. Keep looking for a separate subtitle hint.
        english_hint = any(m[0].casefold() != "multi" for m in search.ENGLISH_MARKERS.finditer(name))
        choices.append(dict(index=index, name=name, hash=digest, seeds=seeds, size=size,
                            english_marker=english_hint))
    return min((c for c in choices if c["seeds"] > threshold), key=rank, default=None)


def cached_candidates(queue, season, aliases, ranges, gaps):
    """Return exact candidates from fresh saved searches; never search the network."""
    if not gaps:
        return {}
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
    return best


def cached_options(queue, season, aliases, ranges, gaps):
    """Read-only hints for the durable follow-up. Never search the network."""
    if not gaps:
        return ""
    best = cached_candidates(queue, season, aliases, ranges, gaps)
    if not best:
        return "No eligible cached match; verify numbering and refresh search"
    return "Review " + "; ".join(
        f"E{ep:02}: search {job}, {item['seeds']} seeds, {item['size'] / 1048576:.1f} MiB"
        for ep, (job, item) in sorted(best.items()))


def queue_cached_gaps(scope, queue, season, aliases, ranges, gaps):
    """Queue only exact, fresh, seeded candidates for gaps without a qB owner."""
    coverage = review.queue_coverage(queue, season, aliases, ranges, gaps, time.time())
    result = dict(queued=[], stalled=sorted(coverage.get("stalled", set())),
                  unresolved=sorted(set(gaps)), errors=[])
    if coverage["state"] != "checked":
        result["errors"].append("qB ownership or batch numbering is ambiguous")
        return result

    unowned = set(gaps) - coverage["queued"]
    candidates = cached_candidates(queue, season, aliases, ranges, unowned)
    if candidates:
        fd = os.open(search.STATE_DIR, os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                result["errors"].append("another recovery submission holds the qB lock")
            else:
                for ep, (job, candidate) in sorted(candidates.items()):
                    try:
                        plan = recover(scope, int(job), ep)
                        selection = plan.get("selection")
                        if not selection:
                            continue
                        applied = recover(scope, int(job), ep, selection)
                        if applied.get("state") == "queued":
                            result["queued"].append(dict(
                                episode=ep, hash=applied.get("candidate", {}).get("hash", candidate["hash"]),
                                state=applied.get("reason", "queued")))
                    except (OSError, RuntimeError, ValueError, sorter.QbtError) as exc:
                        # A sent-but-unacknowledged add is never retried here. The live
                        # owner snapshot below determines whether this gap is resolved.
                        result["errors"].append(f"E{ep:02} {type(exc).__name__}")
        finally:
            os.close(fd)

    final_queue = queue
    if candidates:
        try:
            final_queue = review.live_queue()
        except (OSError, RuntimeError, ValueError, sorter.QbtError) as exc:
            result["errors"].append(f"qB confirmation {type(exc).__name__}")
    final = review.queue_coverage(final_queue, season, aliases, ranges, gaps, time.time())
    if final["state"] == "checked":
        result["stalled"] = sorted(final["stalled"])
        result["unresolved"] = sorted(set(gaps) - final["queued"])
    else:
        result["errors"].append("final qB ownership is ambiguous")
    return result


def run_followup():
    if os.getenv("MEDIA_REVIEW_STDIN") == "1":
        job = json.load(sys.stdin)
        scope, lane = Path(job["Scope"]), job["Lane"]
    else:
        scope, lane = Path(os.environ["MEDIA_REVIEW_SCOPE"]), os.environ["MEDIA_REVIEW_LANE"]

    applied = {}

    def on_gaps(queue, season, aliases, ranges, gaps, *, excluded=()):
        outcome = queue_cached_gaps(scope, queue, season, aliases, ranges, gaps)
        applied.update(outcome)
        applied["excluded"] = excluded
        details = []
        if excluded:
            details.append("Outside verified recovery range: " +
                           ",".join(f"E{ep:02}" for ep in sorted(excluded)[:40]))
        if outcome["queued"]:
            details.append("Queued " + ", ".join(
                f"E{item['episode']:02} {item['hash']} ({item['state']})"
                for item in outcome["queued"]))
        if outcome["unresolved"]:
            details.append("No safe fresh cached source for " +
                           ",".join(f"E{ep:02}" for ep in outcome["unresolved"]))
        if outcome["stalled"]:
            details.append("Stalled source replacement needs an exact swap plan for " +
                           ",".join(f"E{ep:02}" for ep in outcome["stalled"]))
        details.extend(outcome["errors"])
        return "; ".join(details)

    try:
        state, reason = review.review(scope, lane,
                                      on_gaps=on_gaps if lane == "episode-coverage" else None)
        if applied:
            if not any(applied[key] for key in ("excluded", "unresolved", "stalled", "errors")):
                state = "completed"
                queued = "; ".join(
                    f"E{item['episode']:02} {item['hash']} ({item['state']})"
                    for item in applied["queued"])
                reason = "All known episode gaps have qB owners"
                if queued:
                    reason += "; qB confirmed " + queued
            else:
                state = "review"
                reason = "Episode recovery: " + reason
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError,
            sorter.QbtError) as exc:
        state, reason = "deferred", f"Check mount, scope or probe before retry: {type(exc).__name__}"
    print(json.dumps({"state": state, "reason": reason}))


def batch_aliases(scope, season, aliases):
    # Some releases move the exact staging year before the season token.
    label = re.fullmatch(rf"(.+) S{season:02} ((?:19|20)\d\d) ", scope.name.partition("[")[0])
    if label and review.norm(label[1]) in aliases:
        return aliases | {review.norm(label[1]) + label[2]}
    return aliases


def batch_priorities(files, season, aliases, ranges, targets):
    priorities = []
    found = set()
    for row in files:
        name = row["path"]
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or "\\" in name or row["length"] <= 0
                or path.suffix.lower() not in sorter.VIDEO_EXTENSIONS or UNSAFE.search(path.name)):
            raise ValueError("Unexpected batch member")
        number = review.member_number(path.stem, season, aliases, ranges)
        if not number or number in found or not segment_matches(path.name, season, number, aliases):
            raise ValueError(f"Ambiguous episode in batch: {path.name!r}")
        found.add(number)
        priorities.append(int(number in targets))
    if not targets or not targets <= found:
        raise ValueError("Missing requested episodes in batch")
    return priorities


def batch_preview(client, row, season, aliases, ranges, targets, resume=""):
    url = row["fileUrl"]
    digest = search._magnet_info_hash(url)
    # English-release hint only. Still check actual subtitle tracks after download.
    group = "[SubsPlease] "
    group_hint = row["fileName"].startswith(group)
    labelled = group_hint or search.ENGLISH_MARKERS.search(row["fileName"])
    raw_fallback = not labelled and os.getenv("MEDIA_RAW_BATCH_HASH") == digest
    if (search.plugin_error(row["fileName"]) or len(digest) != 40
            or len(parse_qs(urlparse(url).query).get("xt", [])) != 1
            or int(row["nbSeeders"]) < 1 or (not labelled and UNSAFE.search(row["fileName"]))
            or (resume and resume != digest) or (not resume and client.info(digest))):
        raise ValueError("Expected unowned seeded English batch")
    def checked_priorities(files):
        if group_hint and any(not Path(f["path"]).name.startswith(group) for f in files):
            raise ValueError("Batch release group differs from member names")
        priorities = batch_priorities(files, season, aliases, ranges, targets)
        # An unlabelled pack needs explicit language evidence on every wanted file.
        if not labelled and not raw_fallback:
            for member, wanted in zip(files, priorities, strict=True):
                if wanted and not re.search(r"(?i)\beng(?:lish)?(?:[ ._-]?subs?)?\b", Path(member["path"]).stem):
                    raise ValueError("Selected batch member lacks an explicit English marker")
        return priorities

    if resume:
        files = [dict(path=f["name"], length=f["size"]) for f in client.files(digest)]
        priorities = checked_priorities(files)
        batch = dict(hash=digest, files=files, priorities=priorities, resume=True)
    else:
        files = fetch_members(client, url, digest)
        priorities = checked_priorities(files)
        if any(len(Path(f["path"]).parts) != 2 for f in files):
            raise ValueError("Only flat season batches are supported")
        batch = dict(hash=digest, files=files, priorities=priorities)
    if raw_fallback:
        batch["english_unverified"] = True
    return batch


def fetch_members(client, url, digest):
    deadline = time.monotonic() + 45
    while True:
        data = json.loads(client.request("POST", "/api/v2/torrents/fetchMetadata", {"source": url}))
        if data.get("infohash_v1") != digest:
            raise ValueError("Metadata hash mismatch")
        if "info" in data:
            break
        if time.monotonic() >= deadline:
            raise ValueError("Metadata not available yet; no transfer added")
        time.sleep(3)
    return data["info"]["files"]


def inspect_manifest(job, index, *, client=None, rows=None):
    """Read names and sizes only. Never infer episode identity or return a selection."""
    if rows is None:
        rows = saved_results(job)
    if not 0 <= index < len(rows):
        raise ValueError("Expected an existing search result")
    row = rows[index]
    url = row["fileUrl"]
    digest = search._magnet_info_hash(url)
    if (len(digest) != 40 or len(parse_qs(urlparse(url).query).get("xt", [])) != 1
            or int(row["nbSeeders"]) < 1 or UNSAFE.search(row["fileName"])
            or search.plugin_error(row["fileName"])):
        raise ValueError("Expected a seeded season magnet")
    if client is None:
        client = sorter.QbtClient()
    if client.info(digest):
        raise ValueError("Already owned; use the existing qB manifest")
    files = fetch_members(client, url, digest)
    if not isinstance(files, list) or not 1 <= len(files) <= 500:
        raise ValueError("Expected a bounded season manifest")
    members = []
    for f in files:
        name = f["path"]
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or not name.isprintable()
                or path.suffix.lower() not in sorter.VIDEO_EXTENSIONS or int(f["length"]) <= 0):
            raise ValueError("Unsafe or non-video member; no transfer added")
        members.append(dict(path=name, length=int(f["length"])))
    return dict(search=job, index=index, hash=digest, files=members)


def special_priorities(files, title, total):
    if not 1 <= total <= 99 or not title.strip():
        raise ValueError("Expected title and verified positive special count")
    root = Path(files[0]["path"]).parts[0]
    if not root.startswith(title + " ") or "engsub" not in root.casefold():
        raise ValueError("Missing matching title or English subtitle label")
    pattern = re.compile(r"(?:\[[^/]+\] )?" + re.escape(title) + r" - S00SP(\d{2})\.mkv")
    numbers, priorities, seen = set(), [], set()
    for f in files:
        path = Path(f["path"])
        if (len(path.parts) != 3 or path.parts[0] != root or path.parts[1] in (".", "..")
                or str(path) != f["path"] or str(path).casefold() in seen or "\\" in str(path)):
            raise ValueError("Ambiguous batch layout")
        seen.add(str(path).casefold())
        number = 0
        if path.parent.name == "Specials":
            match = pattern.fullmatch(path.name)
            if not match:
                raise ValueError("Unknown special filename")
            number = int(match[1])
            if number:
                if number in numbers:
                    raise ValueError("Duplicate special")
                numbers.add(number)
        priorities.append(int(number > 0))
    if numbers != set(range(1, total + 1)):
        raise ValueError("Unexpected special coverage")
    return priorities


def verify_batch_selection(batch, actual, *, nested=False):
    expected = [(f["path"] if nested else Path(f["path"]).name, f["length"], priority)
                for f, priority in zip(batch["files"], batch["priorities"], strict=True)]
    received = [(f["name"], f["size"], f["priority"]) for f in actual]
    if sorted(received) != sorted(expected):
        raise ValueError("Batch manifest or priorities differ; do not start or re-add")


def wait_for_owner(client, digest, *, started=False):
    """qB acknowledges add and start before the transfer list catches up."""
    for _ in range(20):
        matches = client.info(digest)
        if matches:
            state = matches[0]["state"]
            if state not in {"checkingResumeData", "checkingDL", "checkingUP"} and not (
                    started and state == "stoppedDL"):
                return matches
        time.sleep(0.25)
    return []


def duplicate_evidence(scope, peer, pins):
    """An explicit staging subset can veto a gap, never supply a missing episode."""
    title, season = review.split_title(scope)
    aliases, ranges, totals = review.season_identity(title, season)
    eastern = scope.parent == peer.parent == sorter.EASTERN_STAGING
    cartoon = scope.parent == sorter.ANIME_STAGING and peer.parent == sorter.ws_root_for(None)
    western = scope.parent == peer.parent == sorter.ws_root_for(None)
    peer_title, peer_season = review.split_title(peer)
    # The two undated S02 staging labels split the season across languages.
    # Both must be exact aliases; this is not permission to merge editions.
    split = (western and season == peer_season == 2
             and {title, peer_title} == set(sorter.MAXTON_TITLES))
    if (scope == peer or not (eastern or cartoon or western)
            or not season or (not split and (peer_title, peer_season) != (title, season))
            or len(totals) != 1 or ranges or (not split and "MEDIA_BATCH_INDEX" in os.environ)):
        raise ValueError("Expected the same unambiguous season in supported staging folders")
    total = next(iter(totals))
    label = r"(?: (\d{4}))?"
    if eastern:
        # Require identical year and region, not just matching normalized names.
        if scope.name.partition("[")[0] != peer.name.partition("[")[0]:
            raise ValueError("Different Eastern staging labels")
        label = r" (\d{4}) (?:KOREAN|CHINESE)"
    years = set()
    evidence = {}
    extensions = {".mkv", ".mp4"}
    if western:
        extensions.add(".avi")
    for folder in (scope, peer):
        local_title = title if folder == scope else peer_title
        marker = re.fullmatch(re.escape(local_title) + rf" S{season:02}{label} "
                              rf"\[[-,0-9]+of(?:_|{total}E)w\d+\](?:=(?:raw|check))*", folder.name)
        path = pins.resolve(folder)
        if (not marker or (split and marker[1]) or (western and not split and folder == scope and not marker[1])
                or path.resolve(strict=True) != folder):
            raise ValueError("Unexpected staging label or alias")
        if marker[1]:
            years.add(marker[1])
        before = path.stat()
        videos = []
        for item in sorted(path.iterdir()):
            stat = item.lstat()
            if item.is_symlink() or not item.is_file() or stat.st_dev != before.st_dev:
                raise ValueError("Unverified staging member")
            if item.suffix.lower() in {".srt", ".ass", ".vtt"}:
                continue
            number = review.member_number(item.stem, season, aliases if eastern else {review.norm(local_title)}, [])
            if (item.suffix.lower() not in extensions or not stat.st_size or not number
                    or number > total or not re.search(rf"(?i)\bS{season:02}E\d+", item.stem)):
                raise ValueError("Ambiguous staging episode")
            videos.append((number, item.name, stat.st_size))
        if not videos or before.st_mtime_ns != path.stat().st_mtime_ns:
            raise ValueError("Empty or changing staging folder")
        evidence[str(folder)] = videos
    owned = {row[0] for row in evidence[str(scope)]}
    if len(years) > 1 or (not split and not {row[0] for row in evidence[str(peer)]} <= owned):
        raise ValueError("Peer is not a duplicate subset")
    return evidence


def saved_results(job):
    path = search.STATE_DIR / f"{job}.json"
    if path.is_symlink() or not 0 <= time.time() - path.stat().st_mtime <= 3600:
        raise ValueError("Refresh stale search evidence")
    return json.loads(path.read_text())["results"]


def check_story_order(path, audit, season, aliases, total, batch):
    """Compare a reviewed local production order against explicitly titled batch members."""
    local = audit["local"]
    members = list(path.iterdir())
    if not local or {p.name for p in members} != set(local):
        raise ValueError("Reviewed season membership changed")
    ids = []
    for p in members:
        size, story = local[p.name]
        if (p.is_symlink() or not p.is_file() or p.stat().st_dev != path.stat().st_dev
                or p.stat().st_size != size or size <= 0 or p.suffix.lower() not in sorter.VIDEO_EXTENSIONS
                or not episode(p.name, season, aliases, [])):
            raise ValueError("Reviewed local member changed")
        ids.append(story)
    selected = set()
    for row, wanted in zip(batch["files"], batch["priorities"], strict=True):
        if not wanted:
            continue
        name = Path(row["path"]).name
        ep = episode(name, season, aliases, [])
        story, label = audit["wanted"][str(ep)]
        title = re.search(rf"(?i)S{season:02}E{ep:02}[ ._-]+(.+?)[ ._-]+\d{{3,4}}p\b", name)
        if not title or not review.norm(label) or review.norm(title[1]) != review.norm(label):
            raise ValueError("Batch title differs from reviewed story")
        selected.add(str(ep))
        ids.append(story)
    if selected != set(audit["wanted"]) or sorted(ids) != list(range(1, total + 1)):
        raise ValueError("Expected disjoint and complete story coverage")


def repair_selection(folder, original, title, season, target, files):
    """A failed leaf is not a gap: require a complete, uniquely numbered season."""
    key = review.norm(title)
    total = sorter.EXACT_WESTERN_TOTALS.get((key, season))
    if (not total or len(files) != total or not 1 <= target <= total
            or Path(original).name != original or len(key) < 5):
        raise ValueError("Expected a known complete season and one failed leaf")
    aliases, ranges, _ = review.season_identity(title, season)
    canonical = folder.resolve(strict=True)
    if ranges or any(row.get("save_path") == str(canonical)
                     or any(alias in review.norm(row["name"]) for alias in aliases)
                     for row in review.live_queue()):
        raise ValueError("Conflicting numbering or existing series owner")
    local = {}
    for path in folder.iterdir():
        n = episode(path.name, season, aliases, [])
        if (not n or n in local or path.is_symlink() or not path.is_file()
                or path.suffix.lower() not in sorter.VIDEO_EXTENSIONS):
            raise ValueError("Unexpected local season member")
        local[n] = path
    if set(local) != set(range(1, total + 1)) or local[target].name != original:
        raise ValueError("Expected one exact original per episode")
    path = canonical / original
    before = local[target].stat()
    gate = review.gate
    if gate.cached_digest_for_identity(path, before):
        raise ValueError("A pass already exists")
    profile = gate.decode_profile()
    if not gate.cached_failure_for_identity(path, before, profile):
        # Renaming changes the identity key. Recover only by exact content, never by filename.
        receipt = gate.inspect_content_receipt(local[target])
        if receipt["receipt_status"] != "no_receipt":
            raise ValueError("Existing receipt needs review")
        uri = (gate.ROOT / "receipts.sqlite").resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=30) as db:
            if not gate.cached_decode_failure(db, receipt["sha256"], before.st_size, profile):
                raise ValueError("No current deterministic failure")
    if gate.stat_identity(path, before) != gate.stat_identity(path, local[target].stat()):
        raise ValueError("Original changed during review")
    if (any(len(Path(f["path"]).parts) != 2 for f in files)
            or len({Path(f["path"]).parent for f in files}) != 1):
        raise ValueError("Expected a flat season pack")
    if not all(batch_priorities(files, season, aliases, [], set(local))):
        raise ValueError("Unexpected pack coverage")
    priorities = batch_priorities(files, season, aliases, [], {target})
    if next(f["length"] for f, p in zip(files, priorities) if p) == before.st_size:
        raise ValueError("Replacement has the same size as failed file")
    return priorities


def recover(scope, job, target, approved=None):
    if scope.parent not in (sorter.ANIME_STAGING, sorter.EASTERN_STAGING, sorter.ws_root_for(None)):
        raise ValueError("Expected an existing staging season")
    coverage_only = job is None
    if coverage_only and (approved is not None or "MEDIA_BATCH_INDEX" in os.environ):
        raise ValueError("Coverage only; no batch selection or submission")
    rows = [] if coverage_only else saved_results(job)
    result = dict(scope=str(scope), search=job, episode=target)
    # qB keeps fetched metadata in the API session used to request it.
    batch_client = sorter.QbtClient() if "MEDIA_BATCH_INDEX" in os.environ else None
    resume = os.getenv("MEDIA_BATCH_RESUME_HASH", "")

    def other_owners():
        return [item for item in review.live_queue() if item.get("hash") != resume]

    if resume:
        if batch_client is None or not re.fullmatch("[a-f0-9]{40}", resume):
            raise ValueError("Expected exact batch hash")
        current = batch_client.info(resume)
        if (len(current) != 1 or current[0]["state"] != "stoppedDL"
                or current[0]["save_path"] != str(scope) or current[0]["progress"] != 0):
            raise ValueError("Expected a stopped, unstarted batch in this scope")

    def match(queue, season, aliases, ranges, gaps, *, excluded=()):
        if "MEDIA_BATCH_INDEX" in os.environ:
            index = int(os.environ["MEDIA_BATCH_INDEX"])
            targets = {int(n) for n in os.environ["MEDIA_BATCH_EPISODES"].split(",")}
            if not 0 <= index < len(rows) or target not in targets or not targets <= gaps:
                raise ValueError("Batch selection must match current gaps")
            aliases = batch_aliases(scope, season, aliases)
            coverage = review.queue_coverage(queue, season, aliases, ranges, targets, time.time())
            if coverage["state"] != "checked" or coverage["queued"]:
                raise ValueError("Existing or ambiguous owner")
            result["batch"] = batch_preview(batch_client, rows[index], season, aliases, ranges, targets, resume)
            result["candidate"] = dict(index=index, hash=result["batch"]["hash"])
            return
        if target in gaps:
            result["candidate"] = select(rows, queue, season, target, aliases, ranges)

    writing = approved is not None
    peer = Path(os.environ["MEDIA_RECOVERY_PEER"]) if os.getenv("MEDIA_RECOVERY_PEER") else None
    with PinnedPaths([scope, peer] if peer else [scope], write=writing) as pins:
        kwargs = {"queue_reader": other_owners} if resume else {}
        if peer:
            result["staging_members"] = duplicate_evidence(scope, peer, pins)
            kwargs["duplicate_peer"] = peer
            kwargs["peer_episodes"] = {n for n, _, _ in result["staging_members"][str(peer)]}
        audit = json.loads(os.environ["MEDIA_STORY_ORDER"]) if "MEDIA_STORY_ORDER" in os.environ else None
        failed = os.environ.get("MEDIA_FAILED_LEAF")
        if failed:
            if (not batch_client or peer or resume or audit is not None or scope.parent != sorter.ws_root_for(None)
                    or os.environ["MEDIA_BATCH_EPISODES"] != str(target)):
                raise ValueError("Expected one Western repair target")
            state, reason = review.review(scope, "episode-coverage")
            if state != "completed" or not reason.startswith(review.KNOWN_COVERAGE):
                raise ValueError(reason)
            title, season = review.split_title(scope)
            index = int(os.environ["MEDIA_BATCH_INDEX"])
            pack = inspect_manifest(job, index, client=batch_client, rows=rows)
            folder = pins.resolve(scope)
            priorities = repair_selection(folder, failed, title, season, target, pack["files"])
            result["original"] = review.gate.stat_identity(scope / failed, (folder / failed).stat())
            result["batch"] = dict(pack, priorities=priorities)
            result["candidate"] = dict(index=index, hash=pack["hash"])
            state, reason = "review", "Only replace failed episode after separate playback and language verification"
        elif audit is not None:
            if not batch_client or peer or resume or scope.parent != sorter.ANIME_STAGING:
                raise ValueError("Expected a new reviewed animation batch")
            title, season = review.split_title(scope)
            aliases, ranges, totals = review.season_identity(title, season)
            if not review.mixed_story_order(aliases, season) or len(totals) != 1 or ranges:
                raise ValueError("Expected a verified mixed-order season")
            owner_keys = aliases | {"miraculous", "ladybug"}
            folders = review.indexed_folders(owner_keys)
            if scope not in folders or review.season_overlaps(scope, season, aliases, folders):
                raise ValueError("Unexpected or overlapping season")
            queue = other_owners()
            if any(any(key in review.norm(item["name"]) for key in owner_keys)
                   or item.get("save_path") == str(scope) for item in queue):
                raise ValueError("Possible active series owner")
            match(queue, season, aliases, ranges, {int(n) for n in audit["wanted"]})
            check_story_order(pins.resolve(scope), audit, season, aliases, next(iter(totals)), result["batch"])
            result["story_order"] = audit
            state, reason = "review", "Exact audited story selection"
        else:
            state, reason = review.review(scope, "episode-coverage", on_gaps=None if coverage_only else match, **kwargs)
        result.update(state=state, reason=reason)
        candidate = result.get("candidate")
        batch = result.get("batch")
        if batch:
            existing = {p.name.casefold() for p in pins.resolve(scope).iterdir()}
            if any(Path(f["path"]).name.casefold() in existing for f in batch["files"]):
                raise ValueError("Batch filename already exists in destination")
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
        client = batch_client or sorter.QbtClient()
        options = {"paused": "false", "stopped": "false"}
        if batch and not resume:
            if client.info(candidate["hash"]):
                raise ValueError("Batch acquired a qB owner during review")
            options = {"stopped": "true", "contentLayout": "NoSubfolder",
                       "filePriorities": ",".join(map(str, batch["priorities"]))}
        if peer and duplicate_evidence(scope, peer, pins) != result["staging_members"]:
            raise ValueError("Staging coverage changed before submission")
        if audit is not None:
            check_story_order(pins.resolve(scope), audit, season, aliases, next(iter(totals)), batch)
        pins.recheck()
        preflight([scope], True)
        try:
            if not resume:
                client.request("POST", "/api/v2/torrents/add", {
                    "urls": picked["fileUrl"], "savepath": str(scope),
                    "autoTMM": "false", **options,
                })
        except sorter.QbtError as exc:
            if batch and getattr(exc.__cause__, "code", None) == 400:
                detail = exc.__cause__.read(512)
                if b"filePriorities" in detail:
                    raise ValueError("qB rejected filePriorities; verify metadata cache and length") from exc
                if b"Priority" in detail:
                    raise ValueError("qB rejected a priority value") from exc
            raise
        pins.recheck()
        matches = wait_for_owner(client, candidate["hash"])
        if len(matches) != 1 or matches[0].get("save_path") != str(scope):
            raise ValueError("Add sent; verify exact hash and path before any retry")
        if batch:
            digest = candidate["hash"]
            if matches[0]["state"] != "stoppedDL":
                raise ValueError("Unexpected initial state; inspect existing hash, do not retry")
            client.invalidate_files(digest)
            verify_batch_selection(batch, client.files(digest))
            pins.recheck()
            preflight([scope], True)
            client.request("POST", "/api/v2/torrents/start", {"hashes": digest})
            matches = wait_for_owner(client, digest, started=True)
            if not matches or matches[0]["state"] in {"stoppedDL", "error", "missingFiles"}:
                raise ValueError("Batch start not confirmed; inspect existing hash")
        result.update(state="queued", reason=matches[0]["state"])
        return result


def detach_batch(client, scope, digest, pins, approved=None):
    """Detach a flat recovery batch only; never delete data from a shared folder."""
    if not re.fullmatch("[0-9a-f]{40}", digest) or scope.is_symlink():
        raise ValueError("Expected an exact hash and non-symlink season")
    title, season = review.split_title(scope)
    aliases, ranges, totals = review.season_identity(title, season)
    if not season or len(totals) != 1:
        raise ValueError("Unverified season")

    def snapshot():
        pins.recheck()
        matches = client.info(digest)
        if len(matches) != 1:
            raise ValueError("Expected one qB owner")
        info = matches[0]
        if (info.get("hash") != digest or not sorter.complete(info)
                or info.get("state") not in {"uploading", "stalledUP", "queuedUP", "forcedUP", "stoppedUP", "pausedUP"}
                or info.get("content_path") != str(scope) or info.get("save_path") != str(scope)):
            raise ValueError("Expected a completed flat batch in the reviewed folder")
        client.invalidate_files(digest)
        rows = client.files(digest)
        manifest = [(row["name"], row["size"], row["priority"]) for row in rows]
        numbers = set()
        files = []
        selected_names = set()
        total = next(iter(totals))
        for row in rows:
            if row["priority"] == 0:
                continue
            name = row["name"]
            ep = episode(name, season, aliases, ranges)
            if (Path(name).name != name or Path(name).suffix.lower() not in sorter.VIDEO_EXTENSIONS
                    or not ep or ep > total or ep in numbers or row["progress"] != 1):
                raise ValueError("Unexpected selected member")
            numbers.add(ep)
            selected_names.add(name)
            path = scope / name
            pinned = pins.resolve(scope) / name
            if pinned.is_symlink() or not pinned.is_file():
                raise ValueError("Selected file missing or changed")
            stat = pinned.stat()
            if stat.st_size != row["size"]:
                raise ValueError("Selected file missing or changed")
            files.append(dict(path=str(path), episode=ep, size=stat.st_size, device=stat.st_dev,
                              inode=stat.st_ino, mtime_ns=stat.st_mtime_ns,
                              verification="qbt-complete-size-match", playback="not-checked",
                              english_subtitles="not-checked"))
        if not files or len(rows) <= len(files):
            raise ValueError("Expected a selective recovery batch")
        pinned_scope = pins.resolve(scope)
        for existing in pinned_scope.iterdir():
            if existing.name in selected_names:
                continue
            if existing.is_symlink():
                if existing.suffix.lower() in sorter.VIDEO_EXTENSIONS:
                    raise ValueError("Unverified local video member")
                continue
            if existing.is_dir():
                raise ValueError("Nested content in flat recovery folder")
            if not existing.is_file() or existing.suffix.lower() not in sorter.VIDEO_EXTENSIONS:
                continue
            existing_ep = episode(existing.name, season, aliases, ranges)
            if not existing_ep or existing_ep > total:
                raise ValueError("Unresolved local video episode")
            if existing_ep in numbers:
                raise ValueError("Selected episode already exists in local folder")
        pins.recheck()
        return dict(hash=digest, files=files, disabled=len(rows)-len(files),
                    manifest_sha256=hashlib.sha256(json.dumps(manifest).encode()).hexdigest())

    result = snapshot()
    selection = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    if approved is None:
        return dict(result, selection=selection)
    if approved != selection or snapshot() != result:
        raise ValueError("Batch changed; review the current plan")
    client.delete(digest, False)
    deadline = time.monotonic() + 30
    while client.info(digest):
        if time.monotonic() >= deadline:
            raise RuntimeError("Detach sent; check exact owner before retry")
        time.sleep(0.25)
    pins.recheck()
    for item in result["files"]:
        path = Path(item["path"])
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Detached but retained file changed")
        stat = path.stat()
        if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
                item["device"], item["inode"], item["size"], item["mtime_ns"]):
            raise RuntimeError("Detached but retained file changed")
    pins.recheck()
    return dict(result, detached=True)


def recover_specials(approved):
    title = os.environ["MEDIA_SPECIAL_TITLE"]
    job, index = int(os.environ["QBT_SEARCH_ID"]), int(os.environ["MEDIA_BATCH_INDEX"])
    rows = saved_results(job)
    client = sorter.QbtClient()
    batch = inspect_manifest(job, index, client=client, rows=rows)
    batch["priorities"] = special_priorities(batch["files"], title, int(os.environ["MEDIA_SPECIAL_COUNT"]))
    scope = sorter.ANIME_STAGING
    root = Path(batch["files"][0]["path"]).parts[0]
    digest = batch["hash"]
    result = dict(destination=str(scope / root), batch=batch)
    token = hashlib.sha256(json.dumps([result, rows[index]], sort_keys=True).encode()).hexdigest()
    key = re.sub(r"[\W_]", "", title.casefold())
    if len(key) < 4 or any(key in re.sub(r"[\W_]", "", row["name"].casefold())
                          or row["hash"] == digest for row in client.info()):
        raise ValueError("Short title or existing owner; review manually")
    with PinnedPaths([scope], write=approved is not None) as pins:
        if any(p.name.casefold() == root.casefold() for p in pins.resolve(scope).iterdir()):
            raise ValueError("Batch destination occupied")
        if approved is None:
            return dict(result, selection=token)
        if approved != token:
            raise ValueError("Changed selection")
        pins.recheck()
        preflight([scope], True)
        client.request("POST", "/api/v2/torrents/add", {
            "urls": rows[index]["fileUrl"], "savepath": str(scope), "autoTMM": "false",
            "stopped": "true", "contentLayout": "Original",
            "filePriorities": ",".join(map(str, batch["priorities"])),
        })
        owner = wait_for_owner(client, digest)
        if (len(owner) != 1 or owner[0]["save_path"] != str(scope)
                or owner[0]["state"] != "stoppedDL"):
            raise ValueError("Inspect existing hash; do not re-add")
        client.invalidate_files(digest)
        verify_batch_selection(batch, client.files(digest), nested=True)
        pins.recheck()
        preflight([scope], True)
        client.request("POST", "/api/v2/torrents/start", {"hashes": digest})
        owner = wait_for_owner(client, digest, started=True)
        if len(owner) != 1 or owner[0]["state"] not in ("downloading", "stalledDL", "queuedDL", "forcedDL"):
            raise ValueError("Start not confirmed; inspect existing hash")
        return dict(result, state=owner[0]["state"])


def resume_single(client, scope, digest, pins, approved=None):
    if not re.fullmatch("[a-f0-9]{40}", digest):
        raise ValueError("Expected one exact hash")
    owners = client.info()
    current = [row for row in owners if row["hash"] == digest]
    if len(current) != 1:
        raise ValueError("Expected one current owner")
    info = current[0]
    if (info["state"] != "stoppedDL" or info["progress"] != 0 or info.get("auto_tmm")
            or info["save_path"] != str(scope)):
        raise ValueError("Expected stopped zero-progress manual destination in reviewed season")
    files = client.files(digest)
    if len(files) != 1:
        raise ValueError("Expected one member")
    member = files[0]
    name = member["name"]
    temp = sorter.QBT_TEMP_ROOT
    if (Path(name).name != name or Path(name).suffix.lower() not in sorter.VIDEO_EXTENSIONS
            or UNSAFE.search(name) or UNSAFE.search(info["name"]) or not member["priority"]
            or member["progress"] != 0 or member["size"] != info["size"] or info["size"] <= 0
            or info["content_path"] != str(temp / name)):
        raise ValueError("Unexpected member or temporary path")
    for folder in (scope, temp):
        path = pins.resolve(folder)
        if path.resolve(strict=True) != folder or any(
                child.name.casefold() == name.casefold() for child in path.iterdir()):
            raise ValueError("Unexpected alias or occupied destination")
    others = [row for row in owners if row["hash"] != digest]
    result = dict(hash=digest, scope=str(scope), source=info["content_path"], file=name, size=info["size"])

    def match(season, aliases, ranges, gaps):
        target = episode(name, season, aliases, ranges)
        if (not target or target not in gaps or target != episode(info["name"], season, aliases, ranges)
                or not segment_matches(name, season, target, aliases)):
            raise ValueError("Not a missing single episode")
        coverage = review.queue_coverage(others, season, aliases, ranges, {target}, time.time())
        if coverage["state"] != "checked" or coverage["queued"]:
            raise ValueError("Other or ambiguous owner")
        result["episode"] = target

    state, reason = review.review(scope, "episode-coverage", queue_reader=lambda: others, on_existing_gap=match)
    if state != "review" or "episode" not in result:
        raise ValueError(reason)
    token = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    if approved is None:
        return dict(result, selection=token)
    if token != approved:
        raise ValueError("Changed selection")
    preflight([scope, temp], True)
    latest = client.info()
    fields = ("name", "state", "content_path", "save_path", "size", "progress", "auto_tmm")
    if ([row["hash"] for row in latest if row["hash"] == digest] != [digest]
            or any(row.get(key) != info.get(key) for row in latest if row["hash"] == digest for key in fields)
            or {(row["hash"], row["name"]) for row in latest} != {(row["hash"], row["name"]) for row in owners}):
        raise ValueError("Queue changed during review")
    pins.recheck()
    client.request("POST", "/api/v2/torrents/start", {"hashes": digest})
    live = wait_for_owner(client, digest, started=True)
    if len(live) != 1 or live[0]["save_path"] != str(scope) or live[0]["state"] not in {
            "downloading", "stalledDL", "queuedDL", "checkingDL", "forcedDL"}:
        raise ValueError("Start sent; inspect live owner before retry")
    return dict(result, state=live[0]["state"])


def main(mode):
    if mode == "coverage":
        return recover(Path(os.environ["MEDIA_REVIEW_SCOPE"]), None, None)
    if mode == "manifest":
        return inspect_manifest(int(os.environ["QBT_SEARCH_ID"]), int(os.environ["MEDIA_BATCH_INDEX"]))
    if mode in ("detach-plan", "detach-apply"):
        scope = Path(os.environ["MEDIA_REVIEW_SCOPE"])
        if scope.parent not in (sorter.ANIME_STAGING, sorter.EASTERN_STAGING, sorter.ws_root_for(None)):
            raise ValueError("Expected an existing staging season")
        approved = os.environ["MEDIA_RECOVERY_SELECTION"] if mode == "detach-apply" else None
        with PinnedPaths([scope], write=approved is not None) as pins:
            return detach_batch(sorter.QbtClient(), scope, os.environ["QBT_DETACH_HASH"], pins, approved)
    approved = None
    if mode in ("apply", "specials-apply", "resume-apply"):
        approved = os.environ["MEDIA_RECOVERY_SELECTION"]
    elif mode not in ("plan", "specials-plan", "resume-plan"):
        raise ValueError("Expected plan or apply")
    # Serialize recovery submissions without a persistent lock file.
    fd = os.open(search.STATE_DIR, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if mode.startswith("resume-"):
            scope = Path(os.environ["MEDIA_REVIEW_SCOPE"])
            if scope.parent != sorter.ws_root_for(None):
                raise ValueError("Expected Western staging season")
            with PinnedPaths([scope, sorter.QBT_TEMP_ROOT], write=approved is not None) as pins:
                return resume_single(sorter.QbtClient(), scope, os.environ["QBT_SORT_HASH"], pins, approved)
        if mode.startswith("specials-"):
            return recover_specials(approved)
        return recover(Path(os.environ["MEDIA_REVIEW_SCOPE"]), int(os.environ["QBT_SEARCH_ID"]),
                       int(os.environ["MEDIA_EPISODE"]), approved)
    finally:
        os.close(fd)


if __name__ == "__main__":
    if sys.argv[1:] == ["followup"]:
        run_followup()
        sys.exit(0)
    try:
        print(json.dumps(main(sys.argv[1])))
    except (OSError, ValueError, RuntimeError, KeyError, sorter.QbtError) as exc:
        sys.exit(str(exc))

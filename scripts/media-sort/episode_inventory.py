"""Read-only gap candidates. Never infer absence or queue from a snapshot alone."""
from collections import Counter, defaultdict
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import re
import sys
import time

from media_mount_guard import PinnedPaths, preflight
from review_indexed_scope import member_number, norm, season_identity
import sort_finished_qbt_current as sorter


def stalled(item, now):
    last = int(item.get("last_activity") or 0)
    return (item.get("state") == "stalledDL" and 0 < last <= now - 7 * 86400
            and item.get("progress", 1) < 1 and not item.get("dlspeed"))


def split_title(path):
    parts = re.split(r"(?i)\bS(\d{1,3})\b", path.name.split("[", 1)[0])
    if len(parts) == 1:
        return parts[0].strip(), None
    return parts[0].strip(), int(parts[1]) if len(parts) == 3 else None


def folder_index(folders):
    index = defaultdict(set)
    for path in folders:
        title, season = split_title(path)
        for key in season_identity(title, season)[0]:
            index[key].add((path, season))
    return index


def alias_index(rows, season):
    if not season:
        return {}
    groups = defaultdict(set)
    for row in rows:
        if (row.get("active") == "yes" and row.get("mapping_type") == "alias_append"
                and row.get("season") in (None, "", "0", str(season), f"{season:02}")):
            canonical = row.get("canonical_title") or ""
            if canonical:
                groups[canonical].update(norm(s) for s in [row["alias"], *canonical.split(",")] if norm(s))
    lookup = defaultdict(set)
    for group in groups.values():
        for key in group:
            lookup[key].update(group)
    return lookup


def inspect_season(scope, files, queue, folders, rows, now):
    title, season = split_title(scope)
    if not season or not files:
        return dict(state="identity-review")
    aliases, ranges, totals = season_identity(title, season)
    if not aliases or len(totals) > 1:
        return dict(state="identity-review")
    lookup = rows if isinstance(rows, dict) else alias_index(rows, season)
    pending = list(aliases)
    while pending:
        extra = lookup.get(pending.pop(), set()) - aliases
        pending.extend(extra)
        aliases.update(extra)
    if not isinstance(folders, dict):
        folders = folder_index(folders)
    others = {str(path) for alias in aliases for path, s in folders.get(alias, ())
              if path != scope and s in (None, season)}
    if others:
        return dict(state="overlap", others=sorted(others))
    seen = {member_number(file.stem, season, aliases, ranges) for file in files}
    if None in seen or 0 in seen:
        return dict(state="numbering-review")
    marker = re.search(r"\[(?:[-,\d]+of)?(\d+)Ew", scope.name)
    recorded = int(marker[1]) if marker else None
    known = next(iter(totals), None)
    total = known or recorded
    if (known and recorded and known != recorded) or not max(seen) <= (total or max(seen)) <= 5000:
        return dict(state="total-review")
    gaps = set(range(1, (total or max(seen)) + 1)) - seen
    queued, slow = set(), set()
    for item in queue:
        name = item["name"]
        normalized = item.get("_key") or norm(name)
        if not any(key in normalized for key in aliases):
            continue
        stem = Path(name).stem if Path(name).suffix.lower() in sorter.VIDEO_EXTENSIONS else name
        ep = member_number(stem, season, aliases, ranges)
        if ep is None:
            explicit = sorter.parse_season_episode(name)
            if explicit and explicit[0] != season and not sorter.global_anime_episode(name):
                continue
            return dict(state="queue-review", hash=item.get("hash"))
        if ep in gaps:
            queued.add(ep)
            if stalled(item, now):
                slow.add(ep)
    return dict(state="candidate" if gaps - queued else "covered" if total and not gaps else "pending",
                total=total, known=known, owned=sorted(seen), queued=sorted(queued),
                stalled=sorted(slow), missing=sorted(gaps - queued))


def main():
    started = time.monotonic()
    roots = [sorter.ANIME_STAGING, sorter.EASTERN_STAGING, sorter.ws_root_for(None),
             sorter.WESTERN_FINAL.parent / "_w2sort"]
    required = [*roots, sorter.ANIME_FINAL, sorter.EASTERN_FINAL, sorter.WESTERN_FINAL, sorter.EASTERN_MOVIE_ROOT]
    preflight(required)
    with PinnedPaths(required) as pins:
        client = sorter.QbtClient()
        queue = client.info()
        rows = sorter.manual_alias_rows()
        with redirect_stdout(sys.stderr):
            count = sorter.load_library_index(queue)
        if not count:
            raise ValueError("no library snapshot")
        paths = [Path(row["path"]) for root in required for row in sorter.indexed_children(root)
                 if int(row.get("is_dir") or 0) == 1]
        index = folder_index(paths)
        for item in queue:
            item["_key"] = norm(item["name"])
        results, lookups = {}, {}
        now = time.time()
        for path in paths:
            if path.parent not in roots:
                continue
            files = [Path(row["path"]) for row in sorter.indexed_videos(path)]
            if any(file.parent != path for file in files):
                results[str(path)] = dict(state="nested-review")
            else:
                season = split_title(path)[1]
                if season not in lookups:
                    lookups[season] = alias_index(rows, season)
                results[str(path)] = inspect_season(path, files, queue, index, lookups[season], now)
        pins.recheck()
    # Detailed exports are opt-in. Keep the default interactive report bounded.
    focus = os.getenv("MEDIA_INVENTORY_MATCH", "").casefold()
    selected = {p: r for p, r in results.items() if (
        focus in p.casefold() if focus else r["state"] in ("covered", "total-review") or r.get("stalled")
    )}
    print(json.dumps(dict(entries=count, qb=len(queue), aliases=len(rows),
                          elapsed=round(time.monotonic() - started, 3),
                          counts=Counter(r["state"] for r in results.values()), results=selected)))


if __name__ == "__main__":
    main()

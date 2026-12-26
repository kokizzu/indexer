#!/usr/bin/env python3
"""Plan and verify bounded, resumable HCollection cleanup from qB snapshots.

This module deliberately has no qB client and no media mutation path. A future
apply worker must consume exact stored plans, detach with ``deleteFiles=false``,
and submit the receipts implemented here before it can advance an item.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
import zlib

from media_mount_guard import preflight as default_mount_preflight
from sort_finished_qbt_current import display_title


REPO = Path(__file__).resolve().parents[2]
DEFAULT_DB = REPO / "state/media-sort/hnime-collection.sqlite"
CANONICAL_ROOT = Path("/media/kyz/sshflashtor/_hnime")
LEGACY_ROOTS = (Path("/media/kyz/sshhlashtor/_hnime"),)
MAX_BATCH_LIMIT = 100
HASH_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$", re.IGNORECASE)
EPISODE_SUFFIX_RE = re.compile(
    r"\s*\[\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*Ew0\](?:=unc)?$",
    re.IGNORECASE,
)
EPISODE_NUMBER_PATTERNS = (
    re.compile(r"(?:^|[^A-Za-z0-9])S\d{1,2}\s*E(?:P)?\s*0*(\d{1,3})(?!\d)", re.IGNORECASE),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:episode|ep)\s*[._=-]*0*(\d{1,3})(?!\d)", re.IGNORECASE),
    re.compile(r"(?:^|[\s._-])0*(\d{1,3})(?:v\d+)?(?=$|[\s._[(])", re.IGNORECASE),
)
UNCENSORED_RE = re.compile(r"(?:^|[^A-Za-z0-9])(?:uncensored|uncen|unc)(?:$|[^A-Za-z0-9])", re.IGNORECASE)
SUKEBEI_HOSTS = {"sukebei.nyaa.si", "sukebei.tracker.wf"}
HNIME_TITLE_ALIASES = {"harem": "Harem Camp", "haremcamp": "Harem Camp"}

MountPreflight = Callable[[Iterable[str | Path], bool], Any]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _pack(value: Any) -> tuple[bytes, str]:
    raw = _json_bytes(value)
    return zlib.compress(raw, level=6), _sha256(raw)


def _unpack(payload: bytes, expected_sha256: str) -> dict[str, Any]:
    raw = zlib.decompress(payload)
    if _sha256(raw) != expected_sha256:
        raise ValueError("HCollection queue payload integrity mismatch")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("HCollection queue payload is not an object")
    return value


def _connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("queue database path must be absolute")
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=60, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=60000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    ensure_schema(connection)
    return connection


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS hnime_queue_runs (
        run_id TEXT PRIMARY KEY,
        snapshot_sha256 TEXT NOT NULL,
        snapshot_zlib BLOB NOT NULL,
        canonical_root TEXT NOT NULL,
        legacy_roots_json TEXT NOT NULL,
        created_ns INTEGER NOT NULL
    )""")
    connection.execute("""CREATE TABLE IF NOT EXISTS hnime_queue_items (
        item_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES hnime_queue_runs(run_id),
        qbt_hash TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL,
        plan_sha256 TEXT NOT NULL,
        plan_zlib BLOB NOT NULL,
        created_ns INTEGER NOT NULL,
        updated_ns INTEGER NOT NULL
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS hnime_queue_hash_idx "
                       "ON hnime_queue_items(qbt_hash, created_ns)")
    connection.execute("CREATE INDEX IF NOT EXISTS hnime_queue_run_idx "
                       "ON hnime_queue_items(run_id, status)")
    connection.execute("""CREATE TABLE IF NOT EXISTS hnime_queue_receipts (
        item_id TEXT NOT NULL REFERENCES hnime_queue_items(item_id),
        stage TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL,
        receipt_zlib BLOB NOT NULL,
        created_ns INTEGER NOT NULL,
        PRIMARY KEY(item_id, stage)
    )""")


def _normalise_file(row: dict[str, Any]) -> dict[str, Any]:
    name = str(row.get("name") or "")
    size = row.get("size")
    priority = row.get("priority", 1)
    if not name or "\\" in name or "\x00" in name:
        raise ValueError("manifest has an empty or ambiguous path")
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts or "." in relative.parts:
        raise ValueError(f"unsafe qB manifest path: {name}")
    try:
        size_i = int(size)
        priority_i = int(priority)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid qB manifest size or priority: {name}") from exc
    if size_i < 0 or priority_i < 0:
        raise ValueError(f"negative qB manifest size or priority: {name}")
    return {"name": name, "size": size_i, "priority": priority_i}


def _row_files(row: dict[str, Any]) -> list[dict[str, Any]]:
    values = row.get("files")
    if not isinstance(values, list) or not values:
        raise ValueError("exact qB file manifest is missing")
    files = [_normalise_file(value) for value in values if isinstance(value, dict)]
    if len(files) != len(values):
        raise ValueError("qB file manifest contains a non-object entry")
    files.sort(key=lambda item: (item["name"].casefold(), item["name"], item["size"], item["priority"]))
    names = [item["name"] for item in files]
    if len(names) != len(set(names)):
        raise ValueError("qB manifest contains duplicate member paths")
    return files


def _manifest_size_bytes(files: list[Any]) -> int:
    total = 0
    for entry in files:
        if not isinstance(entry, dict):
            continue
        try:
            total += max(0, int(entry.get("size") or 0))
        except (TypeError, ValueError):
            continue
    return total


def _stable_row(row: dict[str, Any]) -> dict[str, Any]:
    files = row.get("files")
    normalized_files = []
    if isinstance(files, list):
        for entry in files:
            if isinstance(entry, dict):
                normalized_files.append({
                    "name": str(entry.get("name") or ""),
                    "size": entry.get("size"),
                    "priority": entry.get("priority", 1),
                })
    normalized_files.sort(key=lambda item: (item["name"].casefold(), item["name"]))
    fields = (
        "hash", "name", "state", "progress", "amount_left", "category", "tags",
        "tracker", "save_path", "content_path", "size",
    )
    result = {field: row.get(field) for field in fields}
    result["files"] = normalized_files
    return result


def _snapshot_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    rows = snapshot.get("torrents")
    if not isinstance(rows, list):
        rows = snapshot.get("matched_torrents")
    if not isinstance(rows, list):
        rows = []
    merged: dict[str, dict[str, Any]] = {}
    for value in rows:
        if isinstance(value, dict):
            digest = str(value.get("hash") or "").casefold()
            if digest:
                previous = merged.get(digest)
                if previous is not None and _json_bytes(_stable_row(previous)) != _json_bytes(_stable_row(value)):
                    raise ValueError(f"conflicting qB snapshot rows share hash {digest}")
                merged[digest] = dict(value)
    completed = snapshot.get("completed_torrents")
    if isinstance(completed, list):
        for value in completed:
            if isinstance(value, dict):
                digest = str(value.get("hash") or "").casefold()
                if digest:
                    previous = merged.get(digest, {})
                    for field in ("name", "save_path", "content_path", "category", "tags"):
                        before, after = previous.get(field), value.get(field)
                        if before not in (None, "") and after not in (None, "") and before != after:
                            raise ValueError(f"conflicting qB metadata for hash {digest}: {field}")
                    before_files = previous.get("files")
                    after_files = value.get("files")
                    if before_files and after_files:
                        before = _row_files({"files": before_files})
                        after = _row_files({"files": after_files})
                        if before != after:
                            raise ValueError(f"conflicting qB file manifests for hash {digest}")
                    merged[digest] = {**previous, **value}
    return [merged[key] for key in sorted(merged)]


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _absolute_path(value: Any, label: str) -> Path:
    path = Path(str(value or ""))
    if not path.is_absolute() or path == Path("/"):
        raise ValueError(f"{label} must be an absolute non-root path")
    return Path(os.path.normpath(path))


def _source_root(content_path: Path, canonical: Path, legacy: tuple[Path, ...]) -> Path:
    candidates = [root for root in (canonical, *legacy) if _is_under(content_path, root)]
    if not candidates:
        raise ValueError("content path is outside canonical and legacy Hnime roots")
    return max(candidates, key=lambda item: len(item.parts))


def _tracker_urls(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result = []
        for item in value:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                result.append(str(item.get("url") or item.get("tracker") or ""))
        return result
    return []


def resolve_live_trackers(snapshot: dict[str, Any], fetch: Callable) -> None:
    # qB's summary tracker rotates. Never persist full announce URLs or passkeys.
    for row in snapshot["completed_torrents"]:
        row["tracker"] = ""
        try:
            trackers = fetch("/api/v2/torrents/trackers", {"hash": row["hash"]})
            hosts = {(urlparse(url).hostname or "").casefold().rstrip(".")
                     for url in _tracker_urls(trackers)}
        except (ValueError, OSError, RuntimeError):
            continue  # Keep the record if the tracker list cannot be verified.
        matches = hosts & SUKEBEI_HOSTS
        if matches and not hosts.intersection({"nyaa.si", "nyaa.tracker.wf"}):
            row["tracker"] = "https://" + min(matches)


def is_sukebei_tracker(value: Any) -> bool:
    for tracker in _tracker_urls(value):
        host = (urlparse(tracker).hostname or "").casefold().rstrip(".")
        if host in SUKEBEI_HOSTS:
            return True
    return False


def _is_complete(row: dict[str, Any]) -> bool:
    try:
        return float(row.get("progress") or 0) >= 1.0 and int(row.get("amount_left") or 0) == 0
    except (TypeError, ValueError):
        return False


def _matches_collection(row: dict[str, Any], collection: str,
                        roots: tuple[Path, ...]) -> bool:
    key = collection.casefold()
    if str(row.get("category") or "").casefold() == key:
        return True
    tags = row.get("tags") or ""
    if isinstance(tags, str):
        tag_values = tags.split(",")
    elif isinstance(tags, (list, tuple, set)):
        tag_values = tags
    else:
        tag_values = []
    if any(str(tag).strip().casefold() == key for tag in tag_values):
        return True
    for field in ("save_path", "content_path"):
        candidate = Path(str(row.get(field) or ""))
        if candidate.is_absolute() and any(_is_under(candidate, root) for root in roots):
            return True
    return False


def _path_has_symlink(path: Path, stop: Path) -> bool:
    current = path
    while current != stop and _is_under(current, stop):
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
        current = current.parent
    return False


def _resolve_member(row: dict[str, Any], entry: dict[str, Any],
                    source_root: Path) -> Path | None:
    content = Path(str(row.get("content_path") or ""))
    save_path = Path(str(row.get("save_path") or ""))
    relative = Path(*PurePosixPath(entry["name"]).parts)
    candidates: list[Path] = []
    if content.is_absolute():
        if content.is_file() and content.name == relative.name:
            candidates.append(content)
        elif content.is_dir():
            candidates.append(content / relative)
            if relative.parts and relative.parts[0] == content.name:
                candidates.append(content.parent / relative)
    if save_path.is_absolute():
        candidates.append(save_path / relative)
    root_resolved = source_root.resolve(strict=True)
    for candidate in candidates:
        if candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if not _is_under(resolved, root_resolved) or _path_has_symlink(candidate, source_root):
            continue
        try:
            if candidate.is_file() and candidate.stat().st_size == entry["size"]:
                return candidate
        except OSError:
            continue
    return None


def _episode_number(name: str) -> int | None:
    stem = Path(name).stem
    for pattern in EPISODE_NUMBER_PATTERNS[:2]:
        match = pattern.search(stem)
        if match:
            return int(match.group(1))
    generic_matches = list(EPISODE_NUMBER_PATTERNS[2].finditer(stem))
    if generic_matches:
        return int(generic_matches[-1].group(1))
    return None


def _episode_range(numbers: Iterable[int]) -> str:
    ordered = sorted(set(numbers))
    if not ordered:
        return ""
    if ordered == list(range(1, ordered[-1] + 1)):
        return f"{ordered[-1]}Ew0"
    spans: list[str] = []
    first = previous = ordered[0]
    for number in ordered[1:]:
        if number == previous + 1:
            previous = number
            continue
        spans.append(f"{first}-{previous}")
        first = previous = number
    spans.append(f"{first}-{previous}")
    return f"{','.join(spans)}Ew0"


def _hnime_title(name: str) -> str:
    clean = EPISODE_SUFFIX_RE.sub("", name).strip()
    clean = display_title(clean)
    clean = re.sub(r"\s+\d{2,3}-\d{2,3}(?:\s*\[HS\])?(?:\s*\[DVDRip [^]]+\])?$", "", clean, flags=re.I)
    clean = re.sub(
        r"\s*\((?=[^)]*\b(?:DVD|DVDRip|BluRay|BD|WEBRip|WEB-DL|1080p|720p|480p|H\.264|x264|x265)\b)[^)]*\)\s*$",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    clean = re.sub(
        r"\s+[-–—]\s*\d{1,3}(?:\s*[-–—]\s*\d{1,3})?(?:v\d+)?(?=\s|$|[\[(])",
        "",
        clean,
    )
    clean = re.sub(r"\s+", " ", clean).strip(" -–—")
    key = re.sub(r"[\W_]+", "", clean.casefold())
    return HNIME_TITLE_ALIASES.get(key, clean)


def _with_count(name: str, count: int, episode_numbers: Iterable[int] = (),
                uncensored: bool = False, episode_file_count: int | None = None) -> str:
    clean = _hnime_title(name)
    if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean:
        raise ValueError("unsafe Hnime folder title")
    if count < 1:
        raise ValueError("folder has no verified MKV files")
    uncensored = uncensored or bool(UNCENSORED_RE.search(clean))
    clean = re.sub(r"=unc$", "", clean, flags=re.IGNORECASE).rstrip()
    clean = EPISODE_SUFFIX_RE.sub("", clean)
    numbers = set(episode_numbers)
    if numbers and episode_file_count is not None and episode_file_count < count:
        raise ValueError("could not derive an episode number for every MKV file")
    suffix = _episode_range(numbers) or f"{count}Ew0"
    return f"{clean} [{suffix}]" + ("=unc" if uncensored else "")


def _group_title(row: dict[str, Any], source: Path, source_root: Path) -> tuple[str, Path]:
    relative = source.relative_to(source_root)
    if len(relative.parts) > 1:
        return _hnime_title(relative.parts[0]), source_root / relative.parts[0]
    row_title = _hnime_title(display_title(Path(str(row.get("name") or "")).stem))
    source_title = _member_title(source.name)
    row_key, source_key = _group_key(row_title), _group_key(source_title)
    title = source_title if source_title and (not row_title or row_key in source_key) else row_title
    if not title:
        raise ValueError("flat qB member has no safe title")
    return title, source_root


def _group_key(name: str) -> str:
    return re.sub(r"[\W_]+", "", EPISODE_SUFFIX_RE.sub("", name).casefold())


def _member_title(name: str) -> str:
    clean = re.sub(r"^\s*(?:\[[^]]*\]\s*)+", "", Path(name).stem)
    clean = clean.replace(".", " ").replace("_", " ")
    episode = re.search(
        r"(?:\s+[-–—]\s*0*\d{1,3}(?:v\d+)?|\s+S\d{1,2}E\d{1,3}(?:v\d+)?)"
        r"(?=\s|$|[\[(])",
        clean,
        flags=re.IGNORECASE,
    )
    if episode:
        clean = clean[:episode.start()]
    else:
        clean = display_title(clean)
    clean = re.sub(r"\s+", " ", clean).strip(" -–—")
    key = re.sub(r"[\W_]+", "", clean.casefold())
    return HNIME_TITLE_ALIASES.get(key, clean)


def _destination_layout(row: dict[str, Any], entries: list[dict[str, Any]],
                        present: list[dict[str, Any]], source_root: Path,
                        canonical: Path, group_counts: dict[str, int],
                        group_labels: dict[str, str],
                        group_episode_numbers: dict[str, set[int]],
                        group_uncensored: set[str],
                        group_episode_file_counts: dict[str, int]) -> list[dict[str, Any]]:
    content = Path(str(row.get("content_path") or ""))
    content_is_dir = content.is_dir() and not content.is_symlink()
    container = content if content_is_dir else Path(present[0]["source"]).parent
    container_resolved = container.resolve(strict=True)
    root_resolved = source_root.resolve(strict=True)
    if not _is_under(container_resolved, root_resolved):
        raise ValueError("content directory is outside the validated Hnime source root")

    collection_container = (
        container_resolved == root_resolved
        or container.name.casefold() in {"hcollection", "hnime"}
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    if collection_container:
        for member in present:
            source = Path(member["source"]).resolve(strict=True)
            title, source_folder = _group_title(row, source, root_resolved)
            key = _group_key(title)
            groups.setdefault(title, []).append({**member, "_source_folder": str(source_folder), "_group_key": key})
        if not groups:
            raise ValueError("collection has no verified title directories")
        layouts = []
        for group_name in sorted(groups, key=lambda value: (value.casefold(), value)):
            source_folders = {Path(item["_source_folder"]) for item in groups[group_name]}
            source_folder = next(iter(source_folders)) if len(source_folders) == 1 else root_resolved
            key = str(groups[group_name][0]["_group_key"])
            destination_name = group_labels.get(key, group_name)
            mkv_count = group_counts.get(key, sum(
                Path(item["source"]).suffix.casefold() == ".mkv" for item in groups[group_name]
            ))
            target_folder = canonical / _with_count(
                destination_name,
                mkv_count,
                group_episode_numbers.get(key, set()),
                key in group_uncensored,
                group_episode_file_counts.get(key, 0),
            )
            members = []
            for item in groups[group_name]:
                # A resumed qB rename can leave siblings under both old and new labels.
                relative = Path(item["source"]).resolve(strict=True).relative_to(item["_source_folder"])
                members.append({key_name: value for key_name, value in item.items()
                                if not key_name.startswith("_")} | {"destination": str(target_folder / relative)})
            layouts.append({"source_folder": str(source_folder), "folder": str(target_folder),
                            "mkv_count": mkv_count, "members": members})
        return layouts

    if container_resolved == root_resolved:
        base_name = str(row.get("name") or "").strip()
        source_folder = root_resolved
        target_parent = canonical
    else:
        base_name = _hnime_title(container.name)
        try:
            relative_container = container_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError("content directory escaped its expected Hnime root") from exc
        source_folder = container_resolved
        target_parent = canonical / relative_container.parent

    mkv_count = sum(Path(item["source"]).suffix.casefold() == ".mkv" for item in present)
    key = _group_key(base_name)
    base_name = group_labels.get(key, base_name)
    mkv_count = group_counts.get(key, mkv_count)
    folder_name = _with_count(
        base_name,
        mkv_count,
        group_episode_numbers.get(key, set()),
        key in group_uncensored,
        group_episode_file_counts.get(key, 0),
    )
    target_folder = target_parent / folder_name
    members = []
    for item in present:
        source = Path(item["source"]).resolve(strict=True)
        try:
            relative = source.relative_to(source_folder)
        except ValueError as exc:
            raise ValueError("qB member is outside the title folder") from exc
        members.append({**item, "destination": str(target_folder / relative)})
    return [{"source_folder": str(source_folder), "folder": str(target_folder),
             "mkv_count": mkv_count, "members": members}]


def _check_destination_collisions(layouts: list[dict[str, Any]], canonical: Path,
                                  preflight: MountPreflight) -> None:
    canonical_resolved = canonical.resolve(strict=True)
    seen: set[Path] = set()
    for layout in layouts:
        folder = Path(layout["folder"])
        if not folder.is_absolute() or not _is_under(folder, canonical):
            raise ValueError("planned destination is outside canonical _hnime")
        destination_paths = [folder, *(Path(member["destination"]) for member in layout["members"])]
        preflight(destination_paths, True)
        if _path_has_symlink(folder, canonical):
            raise ValueError("destination path contains a symlink")
        resolved_folder = folder.resolve(strict=False)
        if not _is_under(resolved_folder, canonical_resolved):
            raise ValueError("destination resolves outside canonical _hnime")
        if folder.exists() and not folder.is_dir():
            raise ValueError("destination folder path collides with a file")
        for member in layout["members"]:
            destination = Path(member["destination"])
            if destination in seen:
                raise ValueError(f"destination member collision: {destination}")
            seen.add(destination)
            if not _is_under(destination, folder):
                raise ValueError("planned member escapes destination folder")
            if _path_has_symlink(destination.parent, canonical) or destination.is_symlink():
                raise ValueError("destination member path contains a symlink")
            if not _is_under(destination.resolve(strict=False), canonical_resolved):
                raise ValueError("destination member resolves outside canonical _hnime")
            if not destination.exists():
                continue
            source = Path(member["source"])
            try:
                if destination.samefile(source):
                    continue
            except OSError:
                pass
            raise ValueError(f"destination member collision: {destination}")


def _item_id(qbt_hash: str, manifest_sha256: str, layout: Any) -> str:
    return _sha256(_json_bytes({
        "qbt_hash": qbt_hash,
        "manifest_sha256": manifest_sha256,
        "layout": layout,
    }))


def _build_item(row: dict[str, Any], files: list[dict[str, Any]],
                canonical: Path, legacy: tuple[Path, ...],
                preflight: MountPreflight, group_counts: dict[str, int],
                group_labels: dict[str, str],
                group_episode_numbers: dict[str, set[int]],
                group_uncensored: set[str],
                group_episode_file_counts: dict[str, int]) -> tuple[dict[str, Any], str, str]:
    qbt_hash = str(row.get("hash") or "").casefold()
    if not HASH_RE.fullmatch(qbt_hash):
        raise ValueError("qB hash is not a supported exact 40/64-character hex hash")
    content = _absolute_path(row.get("content_path"), "content_path")
    save_path = _absolute_path(row.get("save_path"), "save_path")
    source_root = _source_root(content, canonical, legacy)
    if not (_is_under(save_path, source_root) or _is_under(source_root, save_path)):
        raise ValueError("qB save path and content path do not share an Hnime source scope")
    preflight([source_root, content, save_path], False)
    if content.is_symlink() or _path_has_symlink(content, source_root):
        raise ValueError("source content path contains a symlink")

    present = []
    for entry in files:
        source = _resolve_member(row, entry, source_root)
        if source is None:
            if entry["priority"] > 0:
                raise ValueError(f"selected qB member is missing or size-mismatched: {entry['name']}")
            continue
        present.append({
            "name": entry["name"], "source": str(source), "size": entry["size"],
            "priority": entry["priority"],
        })
    if not present:
        raise ValueError("qB manifest has no present files to preserve")

    layouts = _destination_layout(
        row, files, present, source_root, canonical, group_counts, group_labels,
        group_episode_numbers, group_uncensored, group_episode_file_counts,
    )
    _check_destination_collisions(layouts, canonical, preflight)
    operation = (
        "detach_keep_then_organize"
        if is_sukebei_tracker(row.get("tracker"))
        else "organize_then_qbt_remove_keep"
    )
    needs_organization = any(
        Path(member["source"]) != Path(member["destination"])
        for layout in layouts for member in layout["members"]
    )
    manifest_sha256 = _sha256(_json_bytes(files))
    plan = {
        "qbt_hash": qbt_hash,
        "torrent_name": str(row.get("name") or ""),
        "tracker": _tracker_urls(row.get("tracker")),
        "operation": operation,
        "needs_organization": needs_organization,
        "source_root": str(source_root),
        "canonical_root": str(canonical),
        "manifest": files,
        "manifest_sha256": manifest_sha256,
        "destinations": layouts,
    }
    return plan, manifest_sha256, "exact manifest and destination preflight passed"


def _held_item(row: dict[str, Any], manifest_sha256: str, reason: str,
               canonical: Path) -> tuple[dict[str, Any], str]:
    qbt_hash = str(row.get("hash") or "").casefold()
    plan = {
        "qbt_hash": qbt_hash,
        "torrent_name": str(row.get("name") or ""),
        "operation": "none",
        "source_root": "",
        "canonical_root": str(canonical),
        "manifest": row.get("files") if isinstance(row.get("files"), list) else [],
        "manifest_sha256": manifest_sha256,
        "destinations": [],
    }
    return plan, reason


def _manifest_path_candidates(row: dict[str, Any], entry: dict[str, Any],
                              source_root: Path) -> set[str]:
    """Return possible source paths for overlap checks, including active files."""
    relative = Path(*PurePosixPath(entry["name"]).parts)
    content = Path(str(row.get("content_path") or ""))
    save_path = Path(str(row.get("save_path") or ""))
    candidates: list[Path] = []
    if content.is_absolute():
        if content.is_dir():
            candidates.append(content / relative)
            if relative.parts and relative.parts[0] == content.name:
                candidates.append(content.parent / relative)
        elif relative.name == content.name:
            candidates.append(content)
        elif relative.parts and relative.parts[0] == content.name:
            candidates.append(content.parent / relative)
        else:
            candidates.append(content / relative)
    if save_path.is_absolute():
        candidates.append(save_path / relative)

    root_resolved = source_root.resolve(strict=True)
    result = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if _is_under(resolved, root_resolved):
            result.add(os.path.normcase(str(resolved)))
    return result


def _json_item_title(row: dict[str, Any], plan: dict[str, Any]) -> str:
    layouts = plan.get("destinations") or []
    if len(layouts) == 1:
        title = EPISODE_SUFFIX_RE.sub("", Path(layouts[0]["folder"]).name).strip()
        if title:
            return title
    if len(layouts) > 1:
        titles = [EPISODE_SUFFIX_RE.sub("", Path(layout["folder"]).name).strip()
                  for layout in layouts]
        return ", ".join(title for title in titles if title)
    name = str(row.get("name") or "HCollection item")
    return display_title(Path(name).stem) or name


def _json_item_destination(plan: dict[str, Any], canonical: Path) -> str:
    folders = sorted({str(Path(layout["folder"])) for layout in plan.get("destinations", [])})
    if not folders:
        return str(canonical)
    if len(folders) == 1:
        return folders[0]
    common = Path(os.path.commonpath(folders))
    return str(common if _is_under(common, canonical) else canonical)


def _collision_owners(plans: list[dict[str, Any]]) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    folders: dict[str, set[str]] = {}
    members: dict[str, set[str]] = {}
    for item in plans:
        digest = item["qbt_hash"]
        for layout in item.get("destinations", []):
            folder = os.path.normcase(str(Path(layout["folder"])))
            folders.setdefault(folder, set()).add(digest)
            for member in layout.get("members", []):
                destination = os.path.normcase(str(Path(member["destination"])))
                members.setdefault(destination, set()).add(digest)

    for destination, hashes in members.items():
        if len(hashes) > 1:
            for digest in hashes:
                owners.setdefault(digest, set()).update(hashes - {digest})

    folder_paths = [(Path(path), hashes) for path, hashes in folders.items()]
    member_paths = [(Path(path), hashes) for path, hashes in members.items()]
    for folder, folder_hashes in folder_paths:
        for member, member_hashes in member_paths:
            if not _is_under(folder, member):
                continue
            for folder_hash in folder_hashes:
                for member_hash in member_hashes:
                    if folder_hash != member_hash:
                        owners.setdefault(folder_hash, set()).add(member_hash)
                        owners.setdefault(member_hash, set()).add(folder_hash)
    return owners


def plan_json_snapshot(
    snapshot: dict[str, Any],
    *,
    canonical_root: Path = CANONICAL_ROOT,
    legacy_roots: Iterable[Path] = LEGACY_ROOTS,
    mount_preflight: MountPreflight = default_mount_preflight,
) -> dict[str, Any]:
    """Emit a stateless JSON plan for every completed exact HCollection hash."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a JSON object")
    canonical = Path(os.path.normpath(canonical_root))
    legacy = tuple(Path(os.path.normpath(root)) for root in legacy_roots)
    if not canonical.is_absolute() or canonical == Path("/"):
        raise ValueError("canonical _hnime root must be an absolute non-root path")
    if any(not root.is_absolute() or root == Path("/") for root in legacy):
        raise ValueError("legacy roots must be absolute non-root paths")
    if any(root == canonical for root in legacy):
        raise ValueError("legacy roots cannot alias the canonical destination")

    mount_preflight([canonical], True)
    collection = str(snapshot.get("collection") or "HCollection")
    roots = (canonical, *legacy)
    rows = [row for row in _snapshot_rows(snapshot)
            if _matches_collection(row, collection, roots)]
    active_rows = [row for row in rows if not _is_complete(row)]
    candidates = []
    for row in rows:
        if not _is_complete(row):
            continue
        digest = str(row.get("hash") or "").casefold()
        if not HASH_RE.fullmatch(digest):
            continue
        try:
            size = max(0, int(row.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        candidates.append((size, digest, row))
    candidates.sort(key=lambda value: (value[0], value[1]))

    group_paths: dict[str, set[str]] = {}
    group_labels_seen: dict[str, set[str]] = {}
    active_paths: dict[str, set[str]] = {}
    unresolved_active: set[str] = set()
    for row in active_rows:
        digest = str(row.get("hash") or "").casefold() or "unknown-active-hash"
        try:
            files = _row_files(row)
            content = _absolute_path(row.get("content_path"), "content_path")
            source_root = _source_root(content, canonical, legacy)
            mount_preflight([source_root, content, row.get("save_path")], False)
            for entry in files:
                paths = _manifest_path_candidates(row, entry, source_root)
                if not paths:
                    unresolved_active.add(str(source_root))
                for path in paths:
                    active_paths.setdefault(path, set()).add(digest)
        except (OSError, RuntimeError, ValueError):
            unresolved_active.add("*")

    prepared: list[dict[str, Any]] = []
    mp4_groups: dict[str, set[str]] = {}
    for size, digest, row in candidates:
        try:
            files = _row_files(row)
            content = _absolute_path(row.get("content_path"), "content_path")
            source_root = _source_root(content, canonical, legacy)
            mount_preflight([source_root, content, row.get("save_path")], False)
            present = []
            for entry in files:
                source = _resolve_member(row, entry, source_root)
                if source is None:
                    continue
                present.append((entry, source))
                title, _ = _group_title(row, source, source_root)
                key = _group_key(title)
                group_labels_seen.setdefault(key, set()).add(title)
                if source.suffix.casefold() == ".mkv":
                    group_paths.setdefault(key, set()).add(str(source))
                elif source.suffix.casefold() == ".mp4":
                    mp4_groups.setdefault(key, set()).add(str(source))
            prepared.append({
                "size": size, "hash": digest, "row": row, "files": files,
                "source_root": source_root, "present": present, "error": "",
            })
        except (OSError, RuntimeError, ValueError) as exc:
            raw_manifest = row.get("files") if isinstance(row.get("files"), list) else []
            prepared.append({
                "size": size, "hash": digest, "row": row, "files": raw_manifest,
                "source_root": None, "present": [], "error": str(exc),
            })

    # Only use MP4 episode numbers when there is no MKV coverage for this title.
    mp4_only = set()
    for key, paths in mp4_groups.items():
        if key not in group_paths and all(
            re.search(r"(?: - |S\d{1,2}E)\d{1,3}\b", Path(path).stem, re.I)
            for path in paths
        ):
            group_paths[key] = paths
            mp4_only.add(key)

    # Detached episodes still contribute to the label, never to the qB move manifest.
    coverage_errors = {}
    for key, paths in group_paths.items():
        for folder in {Path(path).parent for path in paths}:
            if folder.parent != canonical or not EPISODE_SUFFIX_RE.search(folder.name):
                continue
            try:
                mount_preflight([folder], False)
                if folder.is_symlink() or _group_key(_hnime_title(folder.name)) != key:
                    raise ValueError("ambiguous canonical title folder")
                extension = ".mp4" if key in mp4_only else ".mkv"
                for sibling in folder.iterdir():
                    if sibling.suffix.casefold() != extension or str(sibling) in paths:
                        continue
                    if str(sibling) in active_paths or sibling.is_symlink():
                        raise ValueError("active or linked episode in title folder")
                    if sibling.is_file() and sibling.stat().st_size > 0:
                        paths.add(str(sibling))
            except (OSError, RuntimeError, ValueError) as exc:
                coverage_errors[key] = str(exc)

    group_counts = {key: len(paths) for key, paths in group_paths.items()}
    group_episode_numbers = {
        key: {number for path in paths if (number := _episode_number(path)) is not None}
        for key, paths in group_paths.items()
    }
    group_episode_file_counts = {
        key: sum(_episode_number(path) is not None for path in paths)
        for key, paths in group_paths.items()
    }
    group_uncensored = {
        key for key, paths in group_paths.items()
        if any(UNCENSORED_RE.search(path) for path in paths)
    }
    group_labels = {
        key: min(labels, key=lambda value: (value.casefold(), value))
        for key, labels in group_labels_seen.items()
    }
    results = []
    plans = []
    for candidate in prepared:
        row = candidate["row"]
        digest = candidate["hash"]
        try:
            if candidate["error"]:
                raise ValueError(candidate["error"])
            for _, source in candidate["present"]:
                title, _ = _group_title(row, source, candidate["source_root"])
                error = coverage_errors.get(_group_key(title))
                if error:
                    raise ValueError(f"cannot verify retained episodes: {error}")
            plan, manifest_sha256, reason = _build_item(
                row, candidate["files"], canonical, legacy, mount_preflight,
                group_counts, group_labels, group_episode_numbers, group_uncensored,
                group_episode_file_counts,
            )
            state = "pending"
        except (OSError, RuntimeError, ValueError) as exc:
            manifest = candidate["files"]
            manifest_sha256 = _sha256(_json_bytes(manifest))
            plan, reason = _held_item(row, manifest_sha256, str(exc), canonical)
            state = "held"
        plan["qbt_hash"] = digest
        source_keys = {
            os.path.normcase(str(Path(member["source"]).resolve(strict=False)))
            for layout in plan.get("destinations", [])
            for member in layout.get("members", [])
        }
        overlaps = set().union(*(active_paths.get(path, set()) for path in source_keys))
        source_root = candidate["source_root"]
        unresolved_in_root = (
            "*" in unresolved_active
            or (source_root is not None and str(source_root) in unresolved_active)
        )
        if overlaps or unresolved_in_root:
            state = "held"
            overlap_reason = (
                "active torrent manifest overlaps this completed item's source paths"
                + (f": {', '.join(sorted(overlaps))}" if overlaps else
                   "; active manifest could not be resolved safely")
            )
            reason = f"{reason}; {overlap_reason}" if reason else overlap_reason
        item_id = _item_id(digest, manifest_sha256, plan.get("destinations", []))
        plans.append({
            "qbt_hash": digest, "destinations": plan.get("destinations", []),
            "manifest_sha256": manifest_sha256, "plan": plan,
            "state": state, "reason": reason, "item_id": item_id,
            "row": row,
        })

    collisions = _collision_owners(plans)
    for prepared_item in plans:
        other_hashes = collisions.get(prepared_item["qbt_hash"], set())
        if other_hashes:
            prepared_item["state"] = "held"
            collision_reason = (
                "planned destination members collide with qB hash(es): "
                + ", ".join(sorted(other_hashes))
            )
            prepared_item["reason"] = (
                f"{prepared_item['reason']}; {collision_reason}"
                if prepared_item["reason"] else collision_reason
            )

        row = prepared_item["row"]
        plan = prepared_item["plan"]
        try:
            source_path = str(_absolute_path(row.get("content_path"), "content_path"))
        except ValueError:
            source_path = str(canonical)
        try:
            manifest = _row_files(row)
        except ValueError:
            manifest = row.get("files") if isinstance(row.get("files"), list) else []
        try:
            size_bytes = max(0, int(row.get("size"))) if row.get("size") is not None else 0
        except (TypeError, ValueError):
            size_bytes = 0
        if size_bytes == 0:
            size_bytes = _manifest_size_bytes(manifest)
        detach_after_move = is_sukebei_tracker(row.get("tracker"))
        payload = {
            "qbt_hash": prepared_item["qbt_hash"],
            "source_path": source_path,
            "save_path": str(row.get("save_path") or ""),
            "canonical_root": str(canonical),
            "manifest": manifest,
            "manifest_sha256": prepared_item["manifest_sha256"],
            "destinations": prepared_item["destinations"],
            "detach_after_move": detach_after_move,
        }
        results.append({
            "id": prepared_item["item_id"],
            "title": _json_item_title(row, plan),
            "state": prepared_item["state"],
            "reason": prepared_item["reason"],
            "sourcePath": source_path,
            "destinationPath": _json_item_destination(plan, canonical),
            "destinationScope": str(canonical),
            "category": "Hnime",
            "sizeBytes": size_bytes,
            "payload": payload,
        })
    return {"items": results}


def _db_item(row: sqlite3.Row) -> dict[str, Any]:
    plan = _unpack(row["plan_zlib"], row["plan_sha256"])
    return {
        "item_id": row["item_id"], "run_id": row["run_id"],
        "qbt_hash": row["qbt_hash"], "manifest_sha256": row["manifest_sha256"],
        "status": row["status"], "reason": row["reason"], **plan,
    }


def load_items(database: str | Path, run_id: str | None = None) -> list[dict[str, Any]]:
    connection = _connect(Path(database))
    try:
        if run_id:
            rows = connection.execute(
                "SELECT * FROM hnime_queue_items WHERE run_id=? ORDER BY created_ns,item_id",
                (run_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM hnime_queue_items ORDER BY created_ns,item_id"
            ).fetchall()
        return [_db_item(row) for row in rows]
    finally:
        connection.close()


def _stored_hashes(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = connection.execute(
        "SELECT * FROM hnime_queue_items ORDER BY updated_ns DESC,created_ns DESC"
    ).fetchall()
    result: dict[str, sqlite3.Row] = {}
    for row in rows:
        result.setdefault(str(row["qbt_hash"]).casefold(), row)
    return result


def plan_snapshot(
    database: str | Path,
    snapshot: dict[str, Any],
    *,
    batch_limit: int = 25,
    canonical_root: Path = CANONICAL_ROOT,
    legacy_roots: Iterable[Path] = LEGACY_ROOTS,
    mount_preflight: MountPreflight = default_mount_preflight,
    retry_held: bool = False,
) -> dict[str, Any]:
    if not 1 <= int(batch_limit) <= MAX_BATCH_LIMIT:
        raise ValueError(f"batch_limit must be between 1 and {MAX_BATCH_LIMIT}")
    canonical = Path(os.path.normpath(canonical_root))
    legacy = tuple(Path(os.path.normpath(root)) for root in legacy_roots)
    if not canonical.is_absolute() or canonical == Path("/"):
        raise ValueError("canonical _hnime root must be an absolute non-root path")
    if any(not root.is_absolute() or root == Path("/") for root in legacy):
        raise ValueError("legacy roots must be absolute non-root paths")
    if any(root == canonical for root in legacy):
        raise ValueError("legacy roots cannot alias the canonical destination")

    # The only write-enabled preflight is for the canonical destination. No
    # media write occurs in this module; the check prevents planning a fallback.
    mount_preflight([canonical], True)
    collection = str(snapshot.get("collection") or "HCollection")
    roots = (canonical, *legacy)
    rows = _snapshot_rows(snapshot)
    stable_rows = [_stable_row(row) for row in rows]
    stable_rows.sort(key=lambda row: (str(row.get("hash") or "").casefold(),
                                      str(row.get("name") or "")))
    stable_snapshot = {"collection": collection, "torrents": stable_rows}
    packed_snapshot, snapshot_sha256 = _pack(stable_snapshot)
    run_id = _sha256(_json_bytes({
        "snapshot_sha256": snapshot_sha256,
        "canonical_root": str(canonical),
        "legacy_roots": [str(root) for root in legacy],
        "naming_policy": "episode-range-v2",
    }))

    active_preserved = 0
    included_non_sukebei = 0
    held_outside_roots = 0
    malformed = 0
    candidates = []
    for row in rows:
        if not _matches_collection(row, collection, roots):
            continue
        if not _is_complete(row):
            active_preserved += 1
            continue
        if not is_sukebei_tracker(row.get("tracker")):
            included_non_sukebei += 1
        digest = str(row.get("hash") or "").casefold()
        if not HASH_RE.fullmatch(digest):
            malformed += 1
            continue
        try:
            size = max(0, int(row.get("size") or 0))
        except (TypeError, ValueError):
            size = 2**63 - 1
        candidates.append((size, digest, row))
    candidates.sort(key=lambda item: (item[0], item[1]))

    group_paths: dict[str, set[str]] = {}
    group_labels_seen: dict[str, set[str]] = {}
    for _, _, row in candidates:
        try:
            files = _row_files(row)
            content = _absolute_path(row.get("content_path"), "content_path")
            source_root = _source_root(content, canonical, legacy)
            mount_preflight([source_root, content, row.get("save_path")], False)
            present = []
            for entry in files:
                source = _resolve_member(row, entry, source_root)
                if source is not None:
                    present.append(source)
            for source in present:
                title, _ = _group_title(row, source, source_root)
                key = _group_key(title)
                group_labels_seen.setdefault(key, set()).add(title)
                if source.suffix.casefold() == ".mkv":
                    group_paths.setdefault(key, set()).add(str(source))
        except (OSError, RuntimeError, ValueError):
            continue
    group_counts = {key: len(paths) for key, paths in group_paths.items()}
    group_episode_numbers = {
        key: {number for path in paths if (number := _episode_number(path)) is not None}
        for key, paths in group_paths.items()
    }
    group_episode_file_counts = {
        key: sum(_episode_number(path) is not None for path in paths)
        for key, paths in group_paths.items()
    }
    group_uncensored = {
        key for key, paths in group_paths.items()
        if any(UNCENSORED_RE.search(path) for path in paths)
    }
    group_labels = {
        key: min(labels, key=lambda value: (value.casefold(), value))
        for key, labels in group_labels_seen.items()
    }

    connection = _connect(Path(database))
    inserted: list[dict[str, Any]] = []
    existing: list[dict[str, Any]] = []
    stale_hashes: list[str] = []
    pending_count = 0
    attempted = 0
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""INSERT OR IGNORE INTO hnime_queue_runs
            (run_id,snapshot_sha256,snapshot_zlib,canonical_root,legacy_roots_json,created_ns)
            VALUES (?,?,?,?,?,?)""", (
                run_id, snapshot_sha256, packed_snapshot, str(canonical),
                json.dumps([str(root) for root in legacy], separators=(",", ":")), time.time_ns(),
            ))
        known = _stored_hashes(connection)
        pending_count = int(connection.execute(
            "SELECT count(*) FROM hnime_queue_items "
            "WHERE status IN ('ready','detached_keep_verified','organized_waiting_qbt_remove')"
        ).fetchone()[0])
        for _, digest, row in candidates:
            try:
                files = _row_files(row)
                raw_manifest_sha256 = _sha256(_json_bytes(files))
            except ValueError:
                malformed += 1
                continue
            prior = known.get(digest)
            if prior is not None:
                if str(prior["manifest_sha256"]) != raw_manifest_sha256:
                    stale_hashes.append(digest)
                    continue
                if prior["status"] != "held" or not retry_held:
                    existing.append(_db_item(prior))
                    continue
            if attempted >= int(batch_limit) or pending_count >= int(batch_limit):
                break
            try:
                plan, manifest_sha256, reason = _build_item(
                    row, files, canonical, legacy, mount_preflight, group_counts, group_labels,
                    group_episode_numbers, group_uncensored, group_episode_file_counts,
                )
                status = "ready"
            except (OSError, RuntimeError, ValueError) as exc:
                plan, _ = _held_item(row, raw_manifest_sha256, str(exc), canonical)
                manifest_sha256 = raw_manifest_sha256
                reason = str(exc)
                status = "held"
                if "outside canonical and legacy Hnime roots" in reason:
                    held_outside_roots += 1
            item_id = _item_id(digest, manifest_sha256, plan.get("destinations", []))
            compressed, plan_sha256 = _pack(plan)
            now = time.time_ns()
            connection.execute("""INSERT OR IGNORE INTO hnime_queue_items
                (item_id,run_id,qbt_hash,manifest_sha256,status,reason,plan_sha256,plan_zlib,created_ns,updated_ns)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (
                    item_id, run_id, digest, manifest_sha256, status, reason,
                    plan_sha256, compressed, now, now,
                ))
            saved = connection.execute(
                "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
            ).fetchone()
            inserted.append(_db_item(saved))
            known[digest] = saved
            attempted += 1
            if status == "ready":
                pending_count += 1
        pending_count = int(connection.execute(
            "SELECT count(*) FROM hnime_queue_items "
            "WHERE status IN ('ready','detached_keep_verified','organized_waiting_qbt_remove')"
        ).fetchone()[0])
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    return {
        "run_id": run_id,
        "snapshot_sha256": snapshot_sha256,
        "batch_limit": int(batch_limit),
        "pending_total": pending_count,
        "retry_held": bool(retry_held),
        "new_items": inserted,
        "existing_items": existing,
        "active_preserved": active_preserved,
        "included_non_sukebei": included_non_sukebei,
        "held_outside_roots": held_outside_roots,
        "malformed": malformed,
        "stale_hashes": stale_hashes,
    }


def _check_files(item: dict[str, Any], *, destination: bool,
                 mount_preflight: MountPreflight) -> list[str]:
    errors = []
    canonical = Path(item["canonical_root"])
    paths = [canonical]
    for layout in item.get("destinations", []):
        paths.append(Path(layout["folder"]))
        for member in layout.get("members", []):
            paths.append(Path(member["source"]))
            paths.append(Path(member["destination"]))
    mount_preflight(paths, destination)
    source_root = Path(item["source_root"]) if item.get("source_root") else None
    source_root_resolved = source_root.resolve(strict=True) if source_root is not None else None
    canonical_resolved = canonical.resolve(strict=True)
    for layout in item.get("destinations", []):
        folder = Path(layout["folder"])
        for member in layout.get("members", []):
            path = Path(member["destination"] if destination else member["source"])
            if destination:
                if not _is_under(path, folder):
                    errors.append(f"destination escaped folder: {path}")
                    continue
                if (_path_has_symlink(folder, canonical)
                        or _path_has_symlink(path.parent, canonical)
                        or not _is_under(path.resolve(strict=False), canonical_resolved)):
                    errors.append(f"destination path escapes canonical _hnime: {path}")
                    continue
            elif source_root is not None and (
                not _is_under(path.resolve(strict=False), source_root_resolved)
                or _path_has_symlink(path, source_root)
            ):
                errors.append(f"source path escapes its expected Hnime root: {path}")
                continue
            if path.is_symlink():
                errors.append(f"symlink member: {path}")
                continue
            if not path.is_file():
                errors.append(f"missing member: {path}")
                continue
            try:
                if path.stat().st_size != int(member["size"]):
                    errors.append(f"size mismatch: {path}")
            except OSError as exc:
                errors.append(f"stat failed: {path}: {type(exc).__name__}")
    return errors


def verify_run(database: str | Path, run_id: str,
               *, mount_preflight: MountPreflight = default_mount_preflight) -> dict[str, Any]:
    items = load_items(database, run_id)
    if not items:
        raise ValueError(f"unknown or empty HCollection run: {run_id}")
    checks = []
    for item in items:
        if item["status"] == "held":
            checks.append({"item_id": item["item_id"], "status": "held", "reason": item["reason"]})
            continue
        errors: list[str] = []
        next_status = "held"
        if item["status"] in {"ready", "detached_keep_verified"}:
            errors = _check_files(item, destination=False, mount_preflight=mount_preflight)
            if not errors:
                try:
                    _check_destination_collisions(
                        item["destinations"], Path(item["canonical_root"]), mount_preflight,
                    )
                    next_status = (
                        "ready_for_external_detach"
                        if item["status"] == "ready" and item["operation"] == "detach_keep_then_organize"
                        else "ready_for_organization"
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    errors = [str(exc)]
        elif item["status"] in {"organized_waiting_qbt_remove", "verified_complete"}:
            errors = _check_files(item, destination=True, mount_preflight=mount_preflight)
            if not errors:
                for layout in item["destinations"]:
                    for member in layout["members"]:
                        source = Path(member["source"])
                        destination = Path(member["destination"])
                        if source != destination and source.exists():
                            errors.append(f"old source still exists: {source}")
                if not errors:
                    next_status = (
                        "ready_for_qbt_remove" if item["status"] == "organized_waiting_qbt_remove"
                        else "verified_complete"
                    )
        else:
            errors = [f"unknown queue state: {item['status']}"]
        if errors:
            next_status = "held"
        checks.append({
            "item_id": item["item_id"],
            "status": next_status,
            "errors": errors,
        })
    return {"run_id": run_id, "checks": checks,
            "ready": sum(check["status"].startswith("ready_for_") for check in checks),
            "held": sum(check["status"] == "held" for check in checks)}


def record_detach_keep_receipt(
    database: str | Path,
    item_id: str,
    *,
    qbt_hashes_before: Iterable[str],
    qbt_hashes_after: Iterable[str],
    delete_files: bool,
    observed_manifest_digest: str,
    mount_preflight: MountPreflight = default_mount_preflight,
) -> dict[str, Any]:
    if delete_files is not False:
        raise ValueError("delete_files must be false for HCollection detach")
    connection = _connect(Path(database))
    try:
        row = connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown HCollection queue item")
        item = _db_item(row)
        if item["qbt_hash"] not in {str(value).casefold() for value in qbt_hashes_before}:
            raise ValueError("exact qB hash was not present before detach")
        if item["qbt_hash"] in {str(value).casefold() for value in qbt_hashes_after}:
            raise ValueError("qB hash is still present; detach receipt rejected")
        if observed_manifest_digest != item["manifest_sha256"]:
            raise ValueError("detach receipt manifest does not match the exact planned manifest")
        if item["operation"] != "detach_keep_then_organize":
            raise ValueError("qB-first detach is reserved for Sukebei torrents")
        if item["status"] not in {"ready", "detached_keep_verified"}:
            raise ValueError(f"item is not ready for detach: {item['status']}")
        errors = _check_files(item, destination=False, mount_preflight=mount_preflight)
        if errors:
            raise ValueError("qB detached files were not verified as kept: " + "; ".join(errors))
        if item["status"] == "detached_keep_verified":
            return item
        receipt = {
            "qbt_hash": item["qbt_hash"],
            "qbt_hash_absent": True,
            "delete_files": False,
            "manifest_sha256": item["manifest_sha256"],
            "verified_kept_paths": [
                member["source"] for layout in item["destinations"] for member in layout["members"]
            ],
        }
        packed, receipt_sha256 = _pack(receipt)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""INSERT OR IGNORE INTO hnime_queue_receipts
            (item_id,stage,receipt_sha256,receipt_zlib,created_ns) VALUES (?, 'detach_keep', ?, ?, ?)""",
            (item_id, receipt_sha256, packed, time.time_ns()))
        connection.execute("""UPDATE hnime_queue_items SET status='detached_keep_verified',
            reason='qB absent, deleteFiles=false, and exact files remain present',updated_ns=?
            WHERE item_id=? AND status='ready'""", (time.time_ns(), item_id))
        connection.commit()
        return _db_item(connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone())
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def record_organization_receipt(
    database: str | Path,
    item_id: str,
    *,
    mount_preflight: MountPreflight = default_mount_preflight,
) -> dict[str, Any]:
    connection = _connect(Path(database))
    try:
        row = connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown HCollection queue item")
        item = _db_item(row)
        sukebei = item["operation"] == "detach_keep_then_organize"
        allowed = ({"detached_keep_verified", "verified_complete"} if sukebei else
                   {"ready", "organized_waiting_qbt_remove", "verified_complete"})
        if item["status"] not in allowed:
            raise ValueError("organization receipt is out of order for this operation")
        errors = _check_files(item, destination=True, mount_preflight=mount_preflight)
        if not errors:
            for layout in item["destinations"]:
                for member in layout["members"]:
                    source = Path(member["source"])
                    destination = Path(member["destination"])
                    if source != destination and source.exists():
                        errors.append(f"old source still exists: {source}")
        if errors:
            raise ValueError("organization receipt failed: " + "; ".join(errors))
        if item["status"] == "verified_complete":
            return item
        receipt = {
            "qbt_hash": item["qbt_hash"],
            "canonical_root": item["canonical_root"],
            "manifest_sha256": item["manifest_sha256"],
            "verified_destinations": [
                member["destination"] for layout in item["destinations"] for member in layout["members"]
            ],
        }
        packed, receipt_sha256 = _pack(receipt)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""INSERT OR IGNORE INTO hnime_queue_receipts
            (item_id,stage,receipt_sha256,receipt_zlib,created_ns) VALUES (?, 'organization', ?, ?, ?)""",
            (item_id, receipt_sha256, packed, time.time_ns()))
        next_status = "verified_complete" if sukebei else "organized_waiting_qbt_remove"
        next_reason = (
            "exact manifest is present under canonical _hnime"
            if sukebei else
            "exact manifest is organized under canonical _hnime; qB removal remains"
        )
        connection.execute("UPDATE hnime_queue_items SET status=?,reason=?,updated_ns=? WHERE item_id=?",
                           (next_status, next_reason, time.time_ns(), item_id))
        connection.commit()
        return _db_item(connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone())
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def record_qbt_remove_receipt(
    database: str | Path,
    item_id: str,
    *,
    qbt_hashes_before: Iterable[str],
    qbt_hashes_after: Iterable[str],
    delete_files: bool,
    observed_manifest_digest: str,
    mount_preflight: MountPreflight = default_mount_preflight,
) -> dict[str, Any]:
    if delete_files is not False:
        raise ValueError("delete_files must be false after organization")
    connection = _connect(Path(database))
    try:
        row = connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown HCollection queue item")
        item = _db_item(row)
        if item["operation"] != "organize_then_qbt_remove_keep":
            raise ValueError("post-organization qB removal is reserved for non-Sukebei items")
        if item["qbt_hash"] not in {str(value).casefold() for value in qbt_hashes_before}:
            raise ValueError("exact qB hash was not present before removal")
        if item["qbt_hash"] in {str(value).casefold() for value in qbt_hashes_after}:
            raise ValueError("qB hash is still present; removal receipt rejected")
        if observed_manifest_digest != item["manifest_sha256"]:
            raise ValueError("qB removal receipt does not match the exact planned manifest")
        if item["status"] not in {"organized_waiting_qbt_remove", "verified_complete"}:
            raise ValueError("qB removal receipt is out of order")
        errors = _check_files(item, destination=True, mount_preflight=mount_preflight)
        if not errors:
            for layout in item["destinations"]:
                for member in layout["members"]:
                    source = Path(member["source"])
                    destination = Path(member["destination"])
                    if source != destination and source.exists():
                        errors.append(f"old source still exists: {source}")
        if errors:
            raise ValueError("qB removal receipt failed file verification: " + "; ".join(errors))
        if item["status"] == "verified_complete":
            return item
        receipt = {
            "qbt_hash": item["qbt_hash"], "qbt_hash_absent": True,
            "delete_files": False, "manifest_sha256": item["manifest_sha256"],
            "verified_destinations": [
                member["destination"] for layout in item["destinations"] for member in layout["members"]
            ],
        }
        packed, receipt_sha256 = _pack(receipt)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""INSERT OR IGNORE INTO hnime_queue_receipts
            (item_id,stage,receipt_sha256,receipt_zlib,created_ns)
            VALUES (?, 'qbt_remove_keep', ?, ?, ?)""",
            (item_id, receipt_sha256, packed, time.time_ns()))
        connection.execute("""UPDATE hnime_queue_items SET status='verified_complete',
            reason='qB removed with files kept after canonical organization verification',updated_ns=?
            WHERE item_id=? AND status='organized_waiting_qbt_remove'""",
            (time.time_ns(), item_id))
        connection.commit()
        return _db_item(connection.execute(
            "SELECT * FROM hnime_queue_items WHERE item_id=?", (item_id,),
        ).fetchone())
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def worker_request(
    database: str | Path,
    item_id: str,
    *,
    mount_preflight: MountPreflight = default_mount_preflight,
) -> dict[str, Any]:
    item = next((row for row in load_items(database) if row["item_id"] == item_id), None)
    if item is None:
        raise ValueError("unknown HCollection queue item")
    verified = verify_run(database, item["run_id"], mount_preflight=mount_preflight)
    check = next(row for row in verified["checks"] if row["item_id"] == item_id)
    if check["status"] == "held":
        raise ValueError("worker request refused by current exact-path verification")
    if item["status"] == "ready":
        stage = (
            "qbt_detach_keep_files" if item["operation"] == "detach_keep_then_organize"
            else "organize_exact_manifest"
        )
    elif item["status"] == "detached_keep_verified":
        stage = "organize_exact_manifest"
    elif item["status"] == "organized_waiting_qbt_remove":
        stage = "qbt_remove_keep_files"
    else:
        return {"item_id": item_id, "stage": "complete", "operation": None}

    request: dict[str, Any] = {
        "request_id": _sha256(f"{item_id}\0{stage}".encode()),
        "item_id": item_id,
        "qbt_hash": item["qbt_hash"],
        "manifest_sha256": item["manifest_sha256"],
        "operation": item["operation"],
        "stage": stage,
        "canonical_root": item["canonical_root"],
        "destinations": item["destinations"],
        "preconditions": {
            "exact_qbt_hash_and_manifest": True,
            "mount_preflight_immediately_before_io": True,
            "no_overwrite": True,
            "cross_mount_fallback_forbidden": True,
        },
    }
    if stage.startswith("qbt_"):
        request["qbt_request"] = {
            "method": "POST",
            "endpoint": "/api/v2/torrents/delete",
            "parameters": {"hashes": item["qbt_hash"], "deleteFiles": "false"},
        }
        request["qbt_preconditions"] = {
            "exact_hash_present_before_request": True,
            "exact_hash_absent_after_request": True,
            "manifest_sha256_matches_plan": True,
        }
        request["receipt"] = "record_detach_keep_receipt" if stage == "qbt_detach_keep_files" else "record_qbt_remove_receipt"
    else:
        request["receipt"] = "record_organization_receipt"
    return request


def status(database: str | Path) -> dict[str, Any]:
    items = load_items(database)
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"items": len(items), "by_status": counts,
            "pending": (counts.get("ready", 0) + counts.get("detached_keep_verified", 0)
                        + counts.get("organized_waiting_qbt_remove", 0))}


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan_parser = subparsers.add_parser("plan", help="plan an offline HCollection snapshot")
    plan_parser.add_argument("--snapshot", required=True, type=Path)
    plan_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    plan_parser.add_argument("--limit", type=int, default=25)
    plan_parser.add_argument("--retry-held", action="store_true")
    json_plan_parser = subparsers.add_parser(
        "json-plan", help="emit an all-items stateless JSON plan from stdin or a snapshot file",
    )
    json_plan_parser.add_argument("--snapshot", type=str, default="-",
                                  help="snapshot JSON path, or - for stdin")
    json_plan_parser.add_argument("--canonical-root", type=Path, default=CANONICAL_ROOT)
    json_plan_parser.add_argument("--legacy-root", type=Path, action="append",
                                  help="accepted legacy source root; may be repeated")
    live_plan_parser = subparsers.add_parser(
        "live-plan", help="inspect live qB HCollection torrents and emit a stateless plan",
    )
    live_plan_parser.add_argument("--canonical-root", type=Path, default=CANONICAL_ROOT)
    live_plan_parser.add_argument("--legacy-root", type=Path, action="append",
                                  help="accepted legacy source root; may be repeated")
    verify_parser = subparsers.add_parser("verify", help="verify an already stored exact plan")
    verify_parser.add_argument("--run-id", required=True)
    verify_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    worker_parser = subparsers.add_parser(
        "worker-request", help="emit the next exact offline worker operation for one item",
    )
    worker_parser.add_argument("--item-id", required=True)
    worker_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    status_parser = subparsers.add_parser("status", help="show durable queue counts")
    status_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
            if not isinstance(snapshot, dict):
                raise ValueError("snapshot must be a JSON object")
            result = plan_snapshot(args.db, snapshot, batch_limit=args.limit,
                                   retry_held=args.retry_held)
        elif args.command == "json-plan":
            if args.snapshot == "-":
                snapshot_text = sys.stdin.read()
            else:
                snapshot_text = Path(args.snapshot).read_text(encoding="utf-8")
            snapshot = json.loads(snapshot_text)
            if not isinstance(snapshot, dict):
                raise ValueError("snapshot must be a JSON object")
            result = plan_json_snapshot(
                snapshot,
                canonical_root=args.canonical_root,
                legacy_roots=args.legacy_root if args.legacy_root is not None else LEGACY_ROOTS,
                mount_preflight=default_mount_preflight,
            )
        elif args.command == "live-plan":
            import qbt_search_queue
            import sort_finished_qbt_current as sorter

            legacy = args.legacy_root if args.legacy_root is not None else list(LEGACY_ROOTS)
            roots = [args.canonical_root, *legacy]
            if len(roots) != 2:
                raise ValueError("live HCollection planner requires exactly one legacy source root")
            client = sorter.QbtClient()
            snapshot = qbt_search_queue.inspect_hnime_collection(client, "HCollection", roots)
            resolve_live_trackers(snapshot, client.json)
            result = plan_json_snapshot(
                snapshot, canonical_root=args.canonical_root, legacy_roots=legacy,
                mount_preflight=default_mount_preflight,
            )
        elif args.command == "verify":
            result = verify_run(args.db, args.run_id)
        elif args.command == "worker-request":
            result = worker_request(args.db, args.item_id)
        else:
            result = status(args.db)
        if args.command in {"json-plan", "live-plan"}:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"HNIME_QUEUE_ERROR\t{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())

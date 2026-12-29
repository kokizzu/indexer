#!/usr/bin/env python3
"""Search qBittorrent plugins and queue one reviewed result."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import sort_finished_qbt_current as sorter


STATE_DIR = sorter.STATE_DIR / "search"
ENGLISH_MARKERS = re.compile(
    r"\b(?:eng(?:lish)?(?:[ ._-]?subs?)?|multi(?:[ ._-]?subs?)?|dual|esub|mubs|subbed)\b",
    re.IGNORECASE,
)


def _post_json(client: Any, endpoint: str, values: dict[str, Any]) -> Any:
    try:
        return json.loads(client.request("POST", endpoint, values))
    except json.JSONDecodeError as exc:
        raise sorter.QbtError(f"qBittorrent returned non-JSON for {endpoint}") from exc


def _magnet_info_hash(url: str) -> str:
    if urlparse(url).scheme != "magnet":
        return ""
    for value in parse_qs(urlparse(url).query).get("xt", []):
        if not value.casefold().startswith("urn:btih:"):
            continue
        digest = value.rsplit(":", 1)[-1]
        if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", digest):
            return digest.lower()
        if re.fullmatch(r"[A-Z2-7]{32}", digest, re.IGNORECASE):
            try:
                return base64.b32decode(digest.upper()).hex()
            except ValueError:
                return ""
    return ""


def search(client: Any, pattern: str, *, timeout: float = 120,
           sleep: Callable[[float], None] = time.sleep) -> tuple[int, list[dict[str, Any]]]:
    job, rows, partial = search_snapshot(client, pattern, timeout=timeout, sleep=sleep)
    if partial:
        raise TimeoutError(f"qBittorrent search {job} exceeded {timeout:g}s")
    return job, rows


def search_snapshot(client: Any, pattern: str, *, timeout: float = 120,
                    sleep: Callable[[float], None] = time.sleep) -> tuple[int, list[dict[str, Any]], bool]:
    """Keep available matches for manual review if a slow plugin misses the deadline."""
    if not pattern.strip():
        raise ValueError("search pattern cannot be empty")
    plugins = client.json("/api/v2/search/plugins")
    enabled = [plugin.get("name", "") for plugin in plugins
               if plugin.get("enabled") and plugin.get("name")]
    if not enabled:
        raise sorter.QbtError("qBittorrent has no enabled search plugins")
    job = _post_json(client, "/api/v2/search/start", {
        "pattern": pattern,
        "plugins": "|".join(enabled),
        "category": "all",
    })
    job_id = int(job["id"])
    deadline = time.monotonic() + timeout
    try:
        partial = False
        while time.monotonic() < deadline:
            statuses = client.json("/api/v2/search/status", {"id": job_id})
            status = next((row for row in statuses if int(row.get("id", -1)) == job_id), None)
            if status is None:
                raise sorter.QbtError(f"qBittorrent search {job_id} disappeared")
            if status.get("status") == "Stopped":
                break
            sleep(1)
        else:
            partial = True
        response = client.json("/api/v2/search/results", {
            "id": job_id, "limit": 0, "offset": 0,
        })
        rows = rank_results(response.get("results", []), pattern)
        if partial and not rows:
            raise TimeoutError(f"qBittorrent search {job_id} exceeded {timeout:g}s without matches")
        return job_id, rows, partial
    finally:
        client.request("POST", "/api/v2/search/delete", {"id": job_id})


def plugin_error(name: str) -> bool:
    return bool(re.search(r"\[error\]\s*:", name, re.IGNORECASE))


def matches_search_title(name: str, pattern: str) -> bool:
    if plugin_error(name):
        return False
    # Korean releases may join title words or separate them with dots.
    # Keep episode tokens in the match, even when the title has no ASCII.
    if re.search(r"[가-힣]", pattern):
        title = re.sub(r"[\W_]", "", pattern.casefold())
        return title in re.sub(r"[\W_]", "", name.casefold())
    cjk = re.findall(r"[\u3400-\u9fff]+", pattern)
    normalized_name = re.sub(r"[^\w]", "", name.casefold())
    if cjk:
        return any(term.casefold() in normalized_name for term in cjk)
    query_tokens = re.findall(r"[a-z0-9]+", pattern.casefold())
    name_tokens = re.findall(r"[a-z0-9]+", name.casefold())
    if not query_tokens:
        return False
    cursor = 0
    for token in query_tokens:
        try:
            cursor = name_tokens.index(token, cursor) + 1
        except ValueError:
            return False
    return True


def _path_under_roots(value: Any, roots: list[Path]) -> bool:
    try:
        candidate = Path(str(value))
    except (TypeError, ValueError):
        return False
    if not candidate.is_absolute():
        return False
    for root in roots:
        try:
            candidate.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _tag_names(value: Any) -> set[str]:
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = []
    return {str(item).strip().casefold() for item in values if str(item).strip()}


def summarize_hnime_inspection(
    categories: Any,
    torrents: list[dict[str, Any]],
    rss_rules: Any,
    rss_feeds: Any,
    collection: str,
    roots: list[Path],
) -> dict[str, Any]:
    key = collection.casefold()
    category_rows = []
    if isinstance(categories, dict):
        for name, value in categories.items():
            row = value if isinstance(value, dict) else {}
            save_path = row.get("savePath") or row.get("save_path") or ""
            category_rows.append({"name": name, "save_path": save_path})

    matched_torrents = []
    state_counts: dict[str, int] = {}
    path_counts: dict[str, int] = {}
    for row in torrents:
        save_path = row.get("save_path") or ""
        content_path = row.get("content_path") or ""
        matched = (
            str(row.get("category") or "").casefold() == key
            or key in _tag_names(row.get("tags"))
            or _path_under_roots(save_path, roots)
            or _path_under_roots(content_path, roots)
        )
        if not matched:
            continue
        state = str(row.get("state") or "unknown")
        state_counts[state] = state_counts.get(state, 0) + 1
        path = str(save_path)
        path_counts[path] = path_counts.get(path, 0) + 1
        matched_torrents.append(row)

    completed_rows = []
    for row in matched_torrents:
        if float(row.get("progress") or 0) < 1 or int(row.get("amount_left") or 0) != 0:
            continue
        completed_rows.append({
            field: row.get(field)
            for field in (
                "hash", "name", "state", "progress", "amount_left", "category", "tags", "tracker",
                "save_path", "content_path", "size",
            )
        })

    matched_rows = [
        {
            field: row.get(field)
            for field in (
                "hash", "name", "state", "progress", "amount_left", "category", "tags", "tracker",
                "save_path", "content_path", "size",
            )
        }
        for row in matched_torrents
    ]

    rule_rows = []
    if isinstance(rss_rules, dict):
        for name, value in rss_rules.items():
            if not isinstance(value, dict):
                continue
            save_path = value.get("savePath") or value.get("save_path") or ""
            assigned_category = value.get("assignedCategory") or value.get("category") or ""
            relevant = (
                str(name).casefold() in {key, "hnime"}
                or str(assigned_category).casefold() in {key, "hnime"}
                or _path_under_roots(save_path, roots)
            )
            if relevant:
                rule_rows.append({
                    "name": name,
                    "enabled": value.get("enabled"),
                    "assigned_category": assigned_category,
                    "save_path": save_path,
                    "add_paused": value.get("addPaused"),
                    "use_regex": value.get("useRegex"),
                })

    feed_rows = []

    def walk_feeds(node: Any, parents: tuple[str, ...] = ()) -> None:
        if not isinstance(node, dict):
            return
        entries = node.get("feeds", node)
        if isinstance(entries, dict):
            for key_name, value in entries.items():
                if not isinstance(value, dict):
                    continue
                name = str(value.get("name") or key_name)
                path = (*parents, name)
                if any(term in "/".join(path).casefold() for term in (key, "hnime")):
                    feed_rows.append({
                        "name": name,
                        "path": list(path),
                        "is_folder": value.get("isFolder"),
                    })
                children = value.get("children")
                if children:
                    walk_feeds(children, path)

    walk_feeds(rss_feeds)

    return {
        "collection": collection,
        "roots": [str(root) for root in roots],
        "categories": category_rows,
        "torrent_summary": {
            "matched": len(matched_torrents),
            "completed": len(completed_rows),
            "active_or_incomplete": len(matched_torrents) - len(completed_rows),
            "by_state": state_counts,
            "by_save_path": path_counts,
        },
        "matched_torrents": matched_rows,
        "completed_torrents": completed_rows,
        "rss_rules": rule_rows,
        "rss_feeds": feed_rows,
    }


def inspect_hnime_collection(client: Any, collection: str, roots: list[Path]) -> dict[str, Any]:
    sorter.preflight_media_paths(roots, False)
    categories = client.json("/api/v2/torrents/categories")
    rss_rules = client.json("/api/v2/rss/rules")
    rss_feeds = client.json("/api/v2/rss/items", {"withData": "false"})
    info_rows = client.info()
    summary = summarize_hnime_inspection(
        categories, info_rows, rss_rules, rss_feeds, collection, roots,
    )
    by_hash = {str(row.get("hash") or "").casefold(): row for row in info_rows}
    for row in summary["completed_torrents"]:
        torrent_hash = str(row.get("hash") or "").casefold()
        row["files"] = [
            {"name": file_row.get("name"), "size": file_row.get("size"), "priority": file_row.get("priority")}
            for file_row in client.files(torrent_hash)
        ] if torrent_hash in by_hash else []
    return summary


def set_category_save_path(
    client: Any,
    category: str,
    expected_current: str,
    destination: Path,
) -> dict[str, Any]:
    category = category.strip()
    destination = Path(destination)
    if not category or not destination.is_absolute() or destination == Path("/"):
        raise ValueError("a category and an absolute destination directory are required")
    categories = client.json("/api/v2/torrents/categories")
    if not isinstance(categories, dict) or category not in categories:
        raise ValueError(f"qBittorrent category {category!r} does not exist")
    row = categories[category] if isinstance(categories[category], dict) else {}
    current = str(row.get("savePath") or row.get("save_path") or "")
    target = str(destination)
    if current == target:
        return {"category": category, "changed": False, "previous": current, "save_path": target}
    if current != expected_current:
        raise ValueError(
            f"qBittorrent category {category!r} save path does not match the reviewed value"
        )
    client.request("POST", "/api/v2/torrents/editCategory", {
        "category": category,
        "savePath": target,
    })
    updated = client.json("/api/v2/torrents/categories")
    if not isinstance(updated, dict) or category not in updated:
        raise sorter.QbtError(f"qBittorrent category {category!r} disappeared after update")
    updated_row = updated[category] if isinstance(updated[category], dict) else {}
    confirmed = str(updated_row.get("savePath") or updated_row.get("save_path") or "")
    if confirmed != target:
        raise sorter.QbtError(f"qBittorrent did not confirm category {category!r} save path")
    return {"category": category, "changed": True, "previous": current, "save_path": target}


def rank_results(rows: list[dict[str, Any]], pattern: str) -> list[dict[str, Any]]:
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("fileName") or "").strip()
        url = str(row.get("fileUrl") or "").strip()
        if (not name or not url or not matches_search_title(name, pattern)
                or urlparse(url).scheme not in {"magnet", "http", "https"}):
            continue
        normalized = sorter.norm(name)
        unique.setdefault((normalized, url), row)
    return sorted(unique.values(), key=lambda row: (
        int(row.get("nbSeeders") or 0) <= 0,
        not bool(ENGLISH_MARKERS.search(str(row.get("fileName") or ""))),
        int(row.get("fileSize") or 0) < 0,
        int(row.get("fileSize") or 0) if int(row.get("fileSize") or 0) >= 0 else 2**63,
        -int(row.get("nbSeeders") or 0),
        str(row.get("fileName") or "").casefold(),
    ))


def save_search_plan(job_id: int, pattern: str, rows: list[dict[str, Any]], *, partial: bool = False) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"{job_id}.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{job_id}.", suffix=".tmp", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"pattern": pattern, "results": rows, "partial": partial}, stream, ensure_ascii=False)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return path


def queue_result(client: Any, plan_id: int, index: int, destination: Path) -> dict[str, Any]:
    sorter.validate_qbt_destination("/api/v2/torrents/add", {"savepath": str(destination)})
    plan_path = STATE_DIR / f"{plan_id}.json"
    plan = json.loads(plan_path.read_text())
    rows = plan.get("results", [])
    if index < 0 or index >= len(rows):
        raise ValueError(f"result index {index} is outside the saved search")
    candidate = rows[index]
    name = str(candidate.get("fileName") or "")
    if not matches_search_title(name, str(plan.get("pattern") or "")):
        raise ValueError("selected result does not match the saved title query")
    if int(candidate.get("nbSeeders") or 0) < 1:
        raise ValueError("refusing a result with zero seeders")
    if int(candidate.get("fileSize") or 0) <= 0:
        raise ValueError("refusing a result with unknown or invalid size")
    url = str(candidate.get("fileUrl") or "")
    if urlparse(url).scheme not in {"magnet", "http", "https"}:
        raise ValueError("unsupported qBittorrent search result URL")
    if sorter.qbt_title_matches(client.info(), name):
        raise ValueError("a matching title is already present in qBittorrent")
    client.request("POST", "/api/v2/torrents/add", {
        "urls": url,
        "savepath": str(destination),
        "autoTMM": "false",
        "paused": "false",
    })
    matches = sorter.qbt_title_matches(client.info(), name)
    return {
        "requested_name": name,
        "destination": str(destination),
        "added": bool(matches),
        "qbt": [{key: match.get(key) for key in ("hash", "name", "state", "progress", "save_path")}
                for match in matches],
    }


def release_metadata_limit(client: Any, torrent_hash: str) -> dict[str, Any]:
    digest = torrent_hash.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise ValueError("provide one exact 40-character torrent hash")
    matches = client.info(digest)
    if len(matches) != 1:
        raise ValueError("exact qBittorrent torrent hash is not present")
    state = str(matches[0].get("state") or "")
    if state not in {"metaDL", "downloading"}:
        raise ValueError(f"refusing to change download limit in qBittorrent state {state!r}")
    client.request("POST", "/api/v2/torrents/setDownloadLimit", {
        "hashes": digest,
        "limit": "0",
    })
    current = client.info(digest)
    if len(current) != 1 or str(current[0].get("hash") or "").lower() != digest:
        raise sorter.QbtError("qBittorrent did not confirm the exact torrent after limit reset")
    return {key: current[0].get(key)
            for key in ("hash", "name", "state", "progress", "save_path")}


def queue_result_selected(client: Any, plan_id: int, index: int, destination: Path,
                          keep_token: str, expected_count: int, *, timeout: float = 180,
                          sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    keep_tokens = [token.strip().casefold() for token in keep_token.split("|") if token.strip()]
    if not keep_tokens or expected_count < 1:
        raise ValueError("one or more keep-file tokens and a positive expected file count are required")
    sorter.validate_qbt_destination("/api/v2/torrents/add", {"savepath": str(destination)})
    plan_path = STATE_DIR / f"{plan_id}.json"
    plan = json.loads(plan_path.read_text())
    rows = plan.get("results", [])
    if index < 0 or index >= len(rows):
        raise ValueError(f"result index {index} is outside the saved search")
    candidate = rows[index]
    name = str(candidate.get("fileName") or "")
    if not matches_search_title(name, str(plan.get("pattern") or "")):
        raise ValueError("selected result does not match the saved title query")
    if int(candidate.get("nbSeeders") or 0) < 1:
        raise ValueError("refusing a result with zero seeders")
    if int(candidate.get("fileSize") or 0) <= 0:
        raise ValueError("refusing a result with unknown or invalid size")
    url = str(candidate.get("fileUrl") or "")
    if urlparse(url).scheme not in {"magnet", "http", "https"}:
        raise ValueError("unsupported qBittorrent search result URL")
    added_hash = _magnet_info_hash(url)
    if not added_hash:
        raise ValueError("selected-file queue requires a magnet URL with a known torrent infohash")
    current_before_add = client.info()
    if any(str(row.get("hash") or "").lower() == added_hash for row in current_before_add):
        raise ValueError("the selected magnet infohash is already present in qBittorrent")
    if sorter.qbt_title_matches(current_before_add, name):
        raise ValueError("a matching title is already present in qBittorrent")

    try:
        client.request("POST", "/api/v2/torrents/add", {
            "urls": url,
            "savepath": str(destination),
            "autoTMM": "false",
            "paused": "false",
        })
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            matches = (client.info(added_hash) if added_hash
                       else sorter.qbt_title_matches(client.info(), name))
            if len(matches) > 1:
                raise ValueError("multiple exact qB matches appeared after adding the selected result")
            if matches:
                matched_hash = str(matches[0].get("hash") or "").lower()
                if not added_hash:
                    added_hash = matched_hash
                elif matched_hash != added_hash:
                    raise ValueError("qBittorrent returned a different hash than the selected magnet")
                if not re.fullmatch(r"[0-9a-f]{40,64}", added_hash):
                    raise ValueError("qBittorrent returned an invalid hash for the added result")
                if not sorter.qbt_title_matches(matches, name):
                    raise ValueError("newly added torrent title does not match the selected search result")
                break
            sleep(0.25)
        if not added_hash or not matches:
            raise TimeoutError("qBittorrent did not expose the newly added torrent")
        deadline = time.monotonic() + timeout
        files: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            files = client.files(added_hash)
            if files and all("index" in row and "name" in row for row in files):
                break
            sleep(0.5)
        if not files or not all("index" in row and "name" in row for row in files):
            raise TimeoutError("qBittorrent did not expose a complete torrent file list")

        def is_selected(row: dict[str, Any]) -> bool:
            parts = Path(str(row.get("name") or "")).parts
            relative_parts = parts[1:] if len(parts) > 1 else parts
            normalized_name = "/".join(relative_parts).casefold()
            return any(token in normalized_name for token in keep_tokens)

        selected = [row for row in files if is_selected(row)]
        if len(selected) != expected_count:
            raise ValueError(
                f"file selection matched {len(selected)} entries, expected exactly {expected_count}; "
                "torrent left without selecting files"
            )
        all_ids = [int(row["index"]) for row in files]
        if len(set(all_ids)) != len(all_ids):
            raise ValueError("qBittorrent returned duplicate file indexes")
        selected_ids = {int(row["index"]) for row in selected}
        excluded_ids = sorted(set(all_ids) - selected_ids)
        excluded_id_set = set(excluded_ids)
        if excluded_ids:
            client.request("POST", "/api/v2/torrents/filePrio", {
                "hash": added_hash,
                "id": "|".join(str(value) for value in excluded_ids),
                "priority": "0",
            })
        verified = client.files(added_hash)
        by_id = {int(row["index"]): row for row in verified if "index" in row}
        if set(by_id) != set(all_ids):
            raise sorter.QbtError("qBittorrent file list changed while applying file selection")
        if any(int(by_id[value].get("priority", 1)) != 0 for value in excluded_ids):
            raise sorter.QbtError("qBittorrent did not confirm all excluded files at priority zero")
        if any(int(by_id[value].get("priority", 1)) <= 0 for value in selected_ids):
            raise sorter.QbtError("qBittorrent did not confirm every selected file remains enabled")
        client.request("POST", "/api/v2/torrents/setDownloadLimit", {
            "hashes": added_hash,
            "limit": "0",
        })
        current = client.info(added_hash)
        if not current:
            raise sorter.QbtError("newly added torrent disappeared after file selection")
        if current[0].get("state") in {"pausedDL", "pausedUP", "stoppedDL", "stoppedUP"}:
            client.request("POST", "/api/v2/torrents/resume", {"hashes": added_hash})
            current = client.info(added_hash)
        if not current or current[0].get("state") in {"pausedDL", "pausedUP", "stoppedDL", "stoppedUP"}:
            raise sorter.QbtError("qBittorrent did not leave the selected torrent running")
        return {
            "added": True,
            "hash": added_hash,
            "destination": str(destination),
            "selected_count": len(selected_ids),
            "excluded_count": len(excluded_ids),
            "excluded_bytes": sum(int(row.get("size") or 0) for row in files
                                  if int(row["index"]) in excluded_id_set),
            "selected_files": [str(row["name"]) for row in selected],
            "qbt": [{key: current[0].get(key)
                     for key in ("hash", "name", "state", "progress", "save_path")}],
        }
    except Exception as exc:
        if added_hash:
            try:
                client.delete(added_hash, delete_files=True)
            except Exception as cleanup_exc:
                raise sorter.QbtError(
                    f"selected-file queue failed ({exc}); exact-hash cleanup also failed ({cleanup_exc})"
                ) from cleanup_exc
        raise


def move_selected(client: Any, torrent_hashes: list[str], source: Path,
                  destination: Path, *, timeout: float = 30,
                  sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    hashes = [value.strip().lower() for value in torrent_hashes]
    if not hashes or any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in hashes):
        raise ValueError("provide one or more exact 40-character torrent hashes")
    if len(set(hashes)) != len(hashes):
        raise ValueError("duplicate torrent hashes are not allowed")
    source = Path(source)
    destination = Path(destination)
    if source == destination:
        raise ValueError("source and destination are identical")
    sorter.validate_qbt_destination("/api/v2/torrents/setLocation", {
        "location": str(destination),
    })

    selected = {str(row.get("hash", "")).lower(): row for row in client.info()}
    missing = [value for value in hashes if value not in selected]
    if missing:
        raise ValueError("selected torrent hash is not present in qBittorrent: " + ",".join(missing))
    mismatched = [value for value in hashes
                  if Path(str(selected[value].get("save_path", ""))) != source]
    if mismatched:
        raise ValueError("selected torrent current save path does not match the reviewed source: "
                         + ",".join(mismatched))
    moving = [value for value in hashes if selected[value].get("state") == "moving"]
    if moving:
        raise ValueError("selected torrent is already moving: " + ",".join(moving))

    response = client.request("POST", "/api/v2/torrents/setLocation", {
        "hashes": "|".join(hashes),
        "location": str(destination),
    })
    deadline = time.monotonic() + timeout
    while True:
        current = {str(row.get("hash", "")).lower(): row for row in client.info()}
        missing = [value for value in hashes if value not in current]
        if missing:
            raise sorter.QbtError("selected torrent disappeared during setLocation: "
                                  + ",".join(missing))
        if all(Path(str(current[value].get("save_path", ""))) == destination for value in hashes):
            return {
                "moved": len(hashes),
                "destination": str(destination),
                "qbt_response": response.strip(),
                "qbt": [{key: current[value].get(key)
                         for key in ("hash", "name", "state", "progress", "save_path")}
                        for value in hashes],
            }
        if time.monotonic() >= deadline:
            confirmed = [value for value in hashes
                         if Path(str(current[value].get("save_path", ""))) == destination]
            remaining = [value for value in hashes if value not in confirmed]
            raise TimeoutError(
                "qBittorrent did not confirm every requested save path before timeout; "
                f"response={response.strip()!r}, confirmed={len(confirmed)}, "
                f"remaining={','.join(remaining)}"
            )
        sleep(0.25)


def remove_verified_duplicate(
    client: Any, torrent_hash: str, source: Path, source_size: int,
    keeper: Path, keeper_size: int, *, english_confirmation: str,
    canonical_identity: str = "",
    timeout: float = 30, sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    digest = torrent_hash.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise ValueError("provide one exact 40-character qBittorrent hash")
    source = Path(source)
    keeper = Path(keeper)
    if not source.is_absolute() or not keeper.is_absolute():
        raise ValueError("source and keeper paths must be absolute")
    same_folder = source.parent == keeper.parent
    if source == keeper:
        raise ValueError("duplicate source and keeper must be distinct files")
    if same_folder:
        if english_confirmation != "confirmed":
            raise ValueError("explicit English-subtitle confirmation is required for the keeper")
    else:
        identity = sorter.norm(canonical_identity)
        if len(identity) < 12 or identity not in sorter.norm(source.name) or identity not in sorter.norm(keeper.name):
            raise ValueError("cross-folder duplicate requires the same explicit canonical title/year in both filenames")
    if source_size <= 0 or keeper_size <= 0:
        raise ValueError("source and keeper sizes must be positive")

    matches = client.info(digest)
    if len(matches) != 1 or str(matches[0].get("hash") or "").lower() != digest:
        raise ValueError("the exact qBittorrent hash is not present exactly once")
    info = matches[0]
    if not sorter.complete(info):
        raise ValueError("refusing to remove an incomplete qBittorrent torrent")
    if Path(str(info.get("content_path") or "")) != source:
        raise ValueError("qBittorrent content path does not match the reviewed duplicate")
    if Path(str(info.get("save_path") or "")) != source.parent:
        raise ValueError("qBittorrent save path does not match the reviewed duplicate folder")
    if not source.is_file() or source.stat().st_size != source_size:
        raise ValueError("duplicate source is missing or its size changed")
    if not keeper.is_file() or keeper.stat().st_size != keeper_size:
        raise ValueError("English keeper is missing or its size changed")
    videos = [
        item for item in client.files(digest)
        if int(item.get("size") or 0) > 0
        and Path(str(item.get("name") or "")).suffix.lower() in sorter.VIDEO_EXTENSIONS
    ]
    if (
        len(videos) != 1
        or Path(str(videos[0].get("name") or "")).name != source.name
        or int(videos[0].get("size") or 0) != source_size
    ):
        raise ValueError("qBittorrent's exact video manifest does not match the reviewed duplicate")
    if sorter.same_file_identity(source, keeper):
        raise ValueError("duplicate source and keeper are the same physical file")

    source_hash = sorter.verify_media_integrity(source) if same_folder else None
    keeper_hash = sorter.verify_media_integrity(keeper)
    if not keeper_hash or (same_folder and not source_hash):
        raise ValueError("the retained keeper must pass full decode; same-folder sources must also pass")

    client.delete(digest, True)
    deadline = time.monotonic() + timeout
    while client.info(digest) or source.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("qBittorrent did not finish removing the exact duplicate before timeout")
        sleep(0.25)
    if (
        not keeper.is_file()
        or keeper.stat().st_size != keeper_size
        or sorter.verify_media_integrity(keeper) != keeper_hash
    ):
        raise sorter.QbtError("verified English keeper changed during exact duplicate removal")
    return {
        "deleted": True,
        "hash": digest,
        "source": str(source),
        "deleted_bytes": source_size,
        "keeper": str(keeper),
        "keeper_bytes": keeper_size,
        "keeper_sha256": keeper_hash,
        "qbt_absent": True,
        "keeper_verified": True,
    }


def detach_completed_keep_files(
    client: Any,
    torrent_hash: str,
    content_path: Path,
    expected_size: int,
    *,
    timeout: float = 30,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    digest = torrent_hash.strip().lower()
    content_path = Path(content_path)
    if not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise ValueError("provide one exact 40-character qBittorrent hash")
    if not content_path.is_absolute() or expected_size <= 0:
        raise ValueError("an absolute content path and positive exact size are required")
    sorter.preflight_media_paths([content_path], True)
    matches = client.info(digest)
    if len(matches) != 1 or str(matches[0].get("hash") or "").lower() != digest:
        raise ValueError("the exact qBittorrent hash is not present exactly once")
    info = matches[0]
    if not sorter.complete(info):
        raise ValueError("refusing to detach an incomplete qBittorrent torrent")
    if Path(str(info.get("content_path") or "")) != content_path:
        raise ValueError("qBittorrent content path does not match the reviewed file")
    if Path(str(info.get("save_path") or "")) != content_path.parent:
        raise ValueError("qBittorrent save path does not match the reviewed folder")
    if not content_path.is_file() or content_path.stat().st_size != expected_size:
        raise ValueError("the retained file is missing or its size changed")
    selected = [row for row in client.files(digest) if int(row.get("priority") or 0) > 0]
    if (
        len(selected) != 1
        or Path(str(selected[0].get("name") or "")).name != content_path.name
        or int(selected[0].get("size") or 0) != expected_size
    ):
        raise ValueError("qBittorrent's selected file manifest does not match the reviewed file")
    if not sorter.verify_media_integrity(content_path):
        raise ValueError("the retained file has no successful full-decode verification")

    client.delete(digest, False)
    deadline = time.monotonic() + timeout
    while client.info(digest):
        if time.monotonic() >= deadline:
            raise TimeoutError("qBittorrent did not remove the exact detached record")
        sleep(0.25)
    sorter.preflight_media_paths([content_path], True)
    if not content_path.is_file() or content_path.stat().st_size != expected_size:
        raise OSError("qBittorrent record was removed but the retained file changed")
    if not sorter.verify_media_integrity(content_path):
        raise OSError("the retained file failed its post-detach full-decode check")
    return {"detached": True, "hash": digest, "path": str(content_path), "size": expected_size}


def remove_empty_metadata_torrent(
    client: Any, torrent_hash: str, expected_name: str, expected_save_path: str,
    *, timeout: float = 30, sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    digest = torrent_hash.strip().lower()
    destination = Path(expected_save_path)
    if not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise ValueError("provide one exact 40-character qBittorrent hash")
    if not expected_name.strip() or not destination.is_absolute():
        raise ValueError("an exact torrent name and absolute save path are required")
    matches = client.info(digest)
    if len(matches) != 1 or str(matches[0].get("hash") or "").lower() != digest:
        raise ValueError("the exact qBittorrent hash is not present exactly once")
    info = matches[0]
    if str(info.get("name") or "") != expected_name:
        raise ValueError("qBittorrent torrent name does not match the reviewed metadata-only item")
    if Path(str(info.get("save_path") or "")) != destination:
        raise ValueError("qBittorrent save path does not match the reviewed destination")
    if (str(info.get("state") or "") != "metaDL"
            or float(info.get("progress") or 0) != 0
            or str(info.get("content_path") or "")
            or int(info.get("size") or 0) != 0):
        raise ValueError("refusing to remove a torrent that is not an empty metadata download")
    if client.files(digest):
        raise ValueError("qBittorrent file manifest is not empty")

    client.delete(digest, False)
    deadline = time.monotonic() + timeout
    while client.info(digest):
        if time.monotonic() >= deadline:
            raise TimeoutError("qBittorrent did not remove the exact metadata-only record")
        sleep(0.25)
    return {"removed": True, "hash": digest, "name": expected_name,
            "save_path": str(destination), "files_deleted": False}


def main(argv: list[str]) -> int:
    if len(argv) == 5 and argv[1] == "inspect-collection":
        try:
            roots = [Path(argv[3]), Path(argv[4])]
            if any(not root.is_absolute() for root in roots):
                raise ValueError("collection roots must be absolute paths")
            client = sorter.QbtClient()
            result = inspect_hnime_collection(client, argv[2], roots)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) >= 3 and argv[1] == "search":
        try:
            client = sorter.QbtClient()
            job_id, rows, partial = search_snapshot(client, " ".join(argv[2:]))
            path = save_search_plan(job_id, " ".join(argv[2:]), rows, partial=partial)
            print(json.dumps({
                "search_id": job_id,
                "partial": partial,
                "plan": str(path),
                "results": [{
                    "index": i,
                    "name": row.get("fileName"),
                    "size": row.get("fileSize"),
                    "seeders": row.get("nbSeeders"),
                    "leechers": row.get("nbLeechers"),
                    "english_marker": bool(ENGLISH_MARKERS.search(str(row.get("fileName") or ""))),
                    "engine": row.get("engineName"),
                } for i, row in enumerate(rows)],
            }, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "queue":
        try:
            sorter.preflight_media_paths([Path(argv[4])], True)
            client = sorter.QbtClient()
            result = queue_result(client, int(argv[2]), int(argv[3]), Path(argv[4]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["added"] else 1
        except (sorter.QbtError, OSError, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 7 and argv[1] == "queue-selected":
        try:
            sorter.preflight_media_paths([Path(argv[4])], True)
            client = sorter.QbtClient()
            result = queue_result_selected(
                client, int(argv[2]), int(argv[3]), Path(argv[4]), argv[5], int(argv[6]),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["added"] else 1
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "release-metadata-limit":
        try:
            client = sorter.QbtClient()
            result = release_metadata_limit(client, argv[2])
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "move-selected":
        try:
            sorter.preflight_media_paths([Path(argv[3]), Path(argv[4])], True)
            client = sorter.QbtClient()
            result = move_selected(client, argv[2].split(","), Path(argv[3]), Path(argv[4]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "set-category-path":
        try:
            destination = Path(argv[4])
            sorter.preflight_media_paths([destination], True)
            client = sorter.QbtClient()
            result = set_category_save_path(client, argv[2], argv[3], destination)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "detach-completed-keep-files":
        try:
            client = sorter.QbtClient()
            result = detach_completed_keep_files(client, argv[2], Path(argv[3]), int(argv[4]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "remove-empty-metadata":
        try:
            client = sorter.QbtClient()
            result = remove_empty_metadata_torrent(client, argv[2], argv[3], argv[4])
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 8 and argv[1] == "remove-verified-duplicate":
        try:
            sorter.preflight_media_paths([Path(argv[3]), Path(argv[5])], True)
            client = sorter.QbtClient()
            result = remove_verified_duplicate(
                client, argv[2], Path(argv[3]), int(argv[4]), Path(argv[5]), int(argv[6]),
                english_confirmation=argv[7],
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 8 and argv[1] == "remove-identified-duplicate":
        try:
            sorter.preflight_media_paths([Path(argv[3]), Path(argv[5])], True)
            client = sorter.QbtClient()
            result = remove_verified_duplicate(
                client, argv[2], Path(argv[3]), int(argv[4]), Path(argv[5]), int(argv[6]),
                english_confirmation="", canonical_identity=argv[7],
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print("usage: qbt_search_queue.py inspect-collection CATEGORY ROOT OLD_ROOT | "
          "search TITLE | queue SEARCH_ID RESULT_INDEX DESTINATION | "
          "queue-selected SEARCH_ID RESULT_INDEX DESTINATION KEEP_TOKEN EXPECTED_COUNT | "
          "release-metadata-limit HASH | move-selected HASH[,HASH...] SOURCE DESTINATION | "
          "set-category-path CATEGORY EXPECTED_CURRENT DESTINATION | "
          "detach-completed-keep-files HASH ABSOLUTE_FILE_PATH EXPECTED_SIZE | "
          "remove-empty-metadata HASH EXACT_NAME ABSOLUTE_SAVE_PATH | "
          "remove-verified-duplicate HASH SOURCE SOURCE_SIZE KEEPER KEEPER_SIZE confirmed | "
          "remove-identified-duplicate HASH SOURCE SOURCE_SIZE KEEPER KEEPER_SIZE CANONICAL_TITLE_YEAR", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

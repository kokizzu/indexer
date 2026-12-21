#!/usr/bin/env python3
"""Search qBittorrent plugins and queue one reviewed result."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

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


def search(client: Any, pattern: str, *, timeout: float = 120,
           sleep: Callable[[float], None] = time.sleep) -> tuple[int, list[dict[str, Any]]]:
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
        while time.monotonic() < deadline:
            statuses = client.json("/api/v2/search/status", {"id": job_id})
            status = next((row for row in statuses if int(row.get("id", -1)) == job_id), None)
            if status is None:
                raise sorter.QbtError(f"qBittorrent search {job_id} disappeared")
            if status.get("status") == "Stopped":
                response = client.json("/api/v2/search/results", {
                    "id": job_id, "limit": 0, "offset": 0,
                })
                return job_id, rank_results(response.get("results", []), pattern)
            sleep(1)
        raise TimeoutError(f"qBittorrent search {job_id} exceeded {timeout:g}s")
    finally:
        client.request("POST", "/api/v2/search/delete", {"id": job_id})


def matches_search_title(name: str, pattern: str) -> bool:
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


def save_search_plan(job_id: int, pattern: str, rows: list[dict[str, Any]]) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"{job_id}.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{job_id}.", suffix=".tmp", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"pattern": pattern, "results": rows}, stream, ensure_ascii=False)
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


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "search":
        try:
            client = sorter.QbtClient()
            job_id, rows = search(client, " ".join(argv[2:]))
            path = save_search_plan(job_id, " ".join(argv[2:]), rows)
            print(json.dumps({
                "search_id": job_id,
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
            client = sorter.QbtClient()
            result = queue_result(client, int(argv[2]), int(argv[3]), Path(argv[4]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["added"] else 1
        except (sorter.QbtError, OSError, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 5 and argv[1] == "move-selected":
        try:
            client = sorter.QbtClient()
            result = move_selected(client, argv[2].split(","), Path(argv[3]), Path(argv[4]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (sorter.QbtError, OSError, ValueError, TimeoutError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print("usage: qbt_search_queue.py search TITLE | queue SEARCH_ID RESULT_INDEX DESTINATION | "
          "move-selected HASH[,HASH...] SOURCE DESTINATION", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

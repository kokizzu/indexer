#!/usr/bin/env python3
"""Set the qBittorrent torrent priority to minimum for data stored under _hgame."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

import sort_finished_qbt_current as sorter
from sort_finished_qbt_current import QbtClient


TARGET_COMPONENT = "_hgame"
MINIMUM_PRIORITY_ENDPOINT = "/api/v2/torrents/bottomPrio"
PAUSED_STATES = {"pausedDL", "pausedUP"}


def path_stored_in_hgame(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return any(part.casefold() == TARGET_COMPONENT for part in Path(value).parts)


def matching_torrents(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        row for row in rows
        if path_stored_in_hgame(row.get("save_path"))
        or path_stored_in_hgame(row.get("content_path"))
    ]


def paused(row: dict[str, Any]) -> bool:
    return str(row.get("state", "")) in PAUSED_STATES


def make_plan(rows: list[dict[str, Any]], created_at: str | None = None) -> dict[str, Any]:
    items = []
    for row in sorted(rows, key=lambda item: str(item.get("hash", "")).lower()):
        torrent_hash = str(row.get("hash", "")).strip().lower()
        if not torrent_hash:
            continue
        items.append({
            "hash": torrent_hash,
            "name": str(row.get("name", "")),
            "save_path": str(row.get("save_path", "")),
            "content_path": str(row.get("content_path", "")),
            "state": str(row.get("state", "")),
            "paused": paused(row),
            "force_start": bool(row.get("force_start", False)),
            "priority_before": row.get("priority"),
            "progress": row.get("progress"),
            "size_bytes": row.get("size"),
        })
    return {
        "schema_version": 1,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "target_component": TARGET_COMPONENT,
        "operation": "set_minimum_torrent_priority",
        "items": items,
    }


def _same_storage_path(planned: dict[str, Any], current: dict[str, Any]) -> bool:
    return (
        str(planned.get("save_path", "")) == str(current.get("save_path", ""))
        and str(planned.get("content_path", "")) == str(current.get("content_path", ""))
        and (
            path_stored_in_hgame(current.get("save_path"))
            or path_stored_in_hgame(current.get("content_path"))
        )
    )


def apply_plan(client: Any, plan: dict[str, Any]) -> dict[str, Any]:
    current_by_hash = {
        str(row.get("hash", "")).lower(): row for row in client.info()
    }
    selected: list[str] = []
    skipped: list[dict[str, str]] = []
    planned_by_hash = {
        str(item.get("hash", "")).lower(): item
        for item in plan.get("items", [])
        if item.get("hash")
    }
    for torrent_hash, item in planned_by_hash.items():
        current = current_by_hash.get(torrent_hash)
        if current is None:
            skipped.append({"hash": torrent_hash, "reason": "torrent_missing"})
        elif not _same_storage_path(item, current):
            skipped.append({"hash": torrent_hash, "reason": "storage_path_changed"})
        else:
            selected.append(torrent_hash)

    response = None
    if selected:
        response = client.request(
            "POST",
            MINIMUM_PRIORITY_ENDPOINT,
            {"hashes": "|".join(selected)},
        )
    return {
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "endpoint": MINIMUM_PRIORITY_ENDPOINT,
        "applied_hashes": selected,
        "skipped": skipped,
        "api_response": response,
    }


def verify_plan(
    plan: dict[str, Any], apply_result: dict[str, Any], rows: list[dict[str, Any]],
) -> dict[str, Any]:
    current_by_hash = {
        str(row.get("hash", "")).lower(): row for row in rows
    }
    planned_by_hash = {
        str(item.get("hash", "")).lower(): item
        for item in plan.get("items", [])
    }
    verified: list[str] = []
    failures: list[dict[str, str]] = []
    after: dict[str, Any] = {}
    for torrent_hash in apply_result.get("applied_hashes", []):
        torrent_hash = str(torrent_hash).lower()
        item = planned_by_hash.get(torrent_hash)
        current = current_by_hash.get(torrent_hash)
        if item is None or current is None:
            failures.append({"hash": torrent_hash, "reason": "torrent_missing_after_apply"})
            continue
        if not _same_storage_path(item, current):
            failures.append({"hash": torrent_hash, "reason": "storage_path_changed_after_apply"})
            continue
        if paused(item) != paused(current):
            failures.append({"hash": torrent_hash, "reason": "paused_state_changed"})
            continue
        if bool(item.get("force_start", False)) != bool(current.get("force_start", False)):
            failures.append({"hash": torrent_hash, "reason": "force_start_changed"})
            continue
        verified.append(torrent_hash)
        after[torrent_hash] = {
            "state": current.get("state"),
            "priority": current.get("priority"),
            "force_start": current.get("force_start", False),
        }
    queue_positions: list[int] = []
    for row in rows:
        try:
            priority = int(row.get("priority", -1))
        except (TypeError, ValueError):
            continue
        if priority >= 0:
            queue_positions.append(priority)
    target_positions = []
    for torrent_hash in verified:
        try:
            priority = int(current_by_hash[torrent_hash].get("priority", -1))
        except (TypeError, ValueError):
            continue
        if priority >= 0:
            target_positions.append(priority)
    applied_count = len(apply_result.get("applied_hashes", []))
    target_positions.sort()
    global_max = max(queue_positions, default=None)
    expected_bottom = (
        list(range(global_max - applied_count + 1, global_max + 1))
        if global_max is not None and applied_count
        else []
    )
    at_bottom = (
        not applied_count
        or (
            not failures
            and len(target_positions) == applied_count
            and target_positions == expected_bottom
        )
    )
    return {
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "verified_hashes": verified,
        "failures": failures,
        "after": after,
        "target_priority_positions": target_positions,
        "global_max_priority": global_max,
        "at_bottom": at_bottom,
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError(f"Unsupported or invalid priority plan: {path}")
    return value


def print_plan(plan: dict[str, Any]) -> None:
    print(f"_hgame torrents: {len(plan['items'])}")
    for item in plan["items"]:
        print(
            f"PLAN\t{item['hash']}\t{item['name']}\t"
            f"state={item['state']}\tpriority={item['priority_before']}\t"
            f"force_start={item['force_start']}\t{item['save_path']}\t{item['content_path']}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply", "verify"))
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()

    client = QbtClient()
    if args.action == "plan":
        matching = matching_torrents(client.info())
        paths = [Path(str(row[key])) for row in matching for key in ("save_path", "content_path")
                 if row.get(key)]
        if paths:
            sorter.preflight_media_paths(paths, False)
        plan = make_plan(matching)
        write_json_atomic(args.plan, plan)
        print_plan(plan)
        return 0

    plan = load_json(args.plan)
    paths = sorter.media_paths_in_data(plan)
    if paths:
        sorter.preflight_media_paths(paths, False)
    if args.action == "apply":
        result = apply_plan(client, plan)
        plan["apply"] = result
        write_json_atomic(args.plan, plan)
        print(
            f"Applied minimum priority to {len(result['applied_hashes'])} torrents; "
            f"skipped {len(result['skipped'])}."
        )
        for item in result["skipped"]:
            print(f"SKIPPED\t{item['hash']}\t{item['reason']}")
        return 0

    apply_result = plan.get("apply")
    if not isinstance(apply_result, dict):
        raise ValueError("Apply the saved plan before verification")
    result = verify_plan(plan, apply_result, client.info())
    plan["verify"] = result
    write_json_atomic(args.plan, plan)
    print(
        f"Verified {len(result['verified_hashes'])}/"
        f"{len(apply_result.get('applied_hashes', []))}; "
        f"failures={len(result['failures'])}; at_bottom={result['at_bottom']} "
        f"(positions={result['target_priority_positions']}, "
        f"queue_max={result['global_max_priority']})."
    )
    for torrent_hash, details in result["after"].items():
        print(
            f"VERIFIED\t{torrent_hash}\tstate={details['state']}\t"
            f"priority={details['priority']}\tforce_start={details['force_start']}"
        )
    for item in result["failures"]:
        print(f"FAILED\t{item['hash']}\t{item['reason']}")
    return 1 if result["failures"] or not result["at_bottom"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

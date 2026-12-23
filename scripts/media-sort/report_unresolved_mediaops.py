#!/usr/bin/env python3
"""Report unresolved Media Ops rows without opening the database for writes."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import quote


UNRESOLVED_STATES = ("pending", "running", "held", "failed")


def report(database_path: Path) -> dict[str, object]:
    database = database_path.resolve(strict=True)
    uri = f"file:{quote(str(database), safe='/')}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute("""
            SELECT r.id AS run_id, r.task, r.queue_name, r.status AS run_status,
                   r.updated_at AS run_updated_at, i.item_id, i.title, i.state,
                   i.source_path, i.destination_path, i.destination_scope,
                   i.category, i.size_bytes, i.reason, i.error, i.updated_at
            FROM media_ops_items AS i
            JOIN media_ops_runs AS r ON r.id = i.run_id
            WHERE i.state IN (?, ?, ?, ?)
            ORDER BY CASE i.state
                         WHEN 'running' THEN 0
                         WHEN 'pending' THEN 1
                         WHEN 'failed' THEN 2
                         WHEN 'held' THEN 3
                         ELSE 4
                     END,
                     r.updated_at DESC, i.run_id, i.item_id
        """, UNRESOLVED_STATES).fetchall()

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return {
        "counts": {
            "items": len(rows),
            "by_state": dict(sorted(counts.items())),
            "runs": len({row["run_id"] for row in rows}),
        },
        "items": [dict(row) for row in rows],
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: report_unresolved_mediaops.py DATABASE", file=sys.stderr)
        return 2
    try:
        print(json.dumps(report(Path(argv[0])), ensure_ascii=False, indent=2))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"read-only Media Ops report failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

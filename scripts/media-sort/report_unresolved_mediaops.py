#!/usr/bin/env python3
"""Report unresolved Media Ops rows without opening the database for writes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import quote


UNRESOLVED_STATES = ("pending", "running", "held", "failed")


def report(database_path: Path, run: str = "", titles: str = "", state: str = "") -> dict[str, object]:
    condition = "i.state IN (?, ?, ?, ?)"
    params = UNRESOLVED_STATES
    if state:
        if not run.strip() or titles or state not in UNRESOLVED_STATES:
            raise ValueError("provide one unresolved state and an integrity run without title fragments")
        condition = "i.run_id=? AND r.queue_name='integrity-check' AND i.state=?"
        params = (run, state)
    elif run or titles:
        terms = tuple(term.strip() for term in titles.split("|") if term.strip())
        if not run.strip() or not 1 <= len(terms) <= 32:
            raise ValueError("provide an integrity run and 1-32 pipe-separated title fragments")
        condition = "i.run_id=? AND r.queue_name='integrity-check' AND (" + " OR ".join(
            "instr(lower(i.source_path), lower(?)) > 0" for _ in terms
        ) + ")"
        params = (run, *terms)
    database = database_path.resolve(strict=True)
    uri = f"file:{quote(str(database), safe='/')}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(f"""
            SELECT r.id AS run_id, r.task, r.queue_name, r.status AS run_status,
                   r.updated_at AS run_updated_at, i.item_id, i.title, i.state,
                   i.source_path, i.destination_path, i.destination_scope,
                   i.category, i.size_bytes, i.reason, i.error, i.updated_at
            FROM media_ops_items AS i
            JOIN media_ops_runs AS r ON r.id = i.run_id
            WHERE {condition}
            ORDER BY CASE i.state
                         WHEN 'running' THEN 0
                         WHEN 'pending' THEN 1
                         WHEN 'failed' THEN 2
                         WHEN 'held' THEN 3
                         ELSE 4
                     END,
                     r.updated_at DESC, i.run_id, i.item_id
            {"LIMIT 2001" if run else ""}
        """, params).fetchall()
        if run and len(rows) > 2000:
            raise ValueError("more than 2000 matches; narrow the title fragments")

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


def history(database_path: Path, filename: str) -> dict[str, object]:
    """Report recorded events, not inferred file disposition."""
    if not filename or filename in (".", "..") or Path(filename).name != filename:
        raise ValueError("expected one exact filename")
    suffix = "/" + filename
    uri = database_path.resolve(strict=True).as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT run_id, item_id, source_path, destination_path, created_at AS event_time,
                   'path-change' AS event, indexed
            FROM media_ops_path_changes
            WHERE substr(source_path, -length(:suffix))=:suffix OR substr(destination_path, -length(:suffix))=:suffix
            UNION ALL
            SELECT run_id, item_id, source_path, destination_path, updated_at, state, NULL
            FROM media_ops_items
            WHERE substr(source_path, -length(:suffix))=:suffix OR substr(destination_path, -length(:suffix))=:suffix
            ORDER BY event_time, run_id, item_id LIMIT 501
        """, {"suffix": suffix}).fetchall()
    return {"history": [dict(row) for row in rows[:500]], "truncated": len(rows) > 500}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: report_unresolved_mediaops.py DATABASE", file=sys.stderr)
        return 2
    try:
        filename = os.getenv("MEDIA_REVIEW_FILENAME")
        run = os.getenv("MEDIA_REVIEW_INTEGRITY_RUN", "")
        titles = os.getenv("MEDIA_REVIEW_TITLES", "")
        state = os.getenv("MEDIA_REVIEW_STATE", "")
        if filename is not None and (run or titles or state):
            raise ValueError("filename history cannot be combined with integrity filters")
        data = history(Path(argv[0]), filename) if filename is not None else report(Path(argv[0]), run, titles, state)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"read-only Media Ops report failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

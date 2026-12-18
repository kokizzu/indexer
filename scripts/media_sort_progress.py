#!/usr/bin/env python3
"""Update Indexer's local media-sort progress ledger from a TSV plan."""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
from pathlib import Path
import sqlite3
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "mediaops" / "schema.sql"
DEFAULT_DB = ROOT / "state" / "media-sort" / "progress.sqlite"
TERMINAL_STATES = ("moved", "deleted", "done")
CATEGORY_NAMES = {"_as", "_as-new", "_ws", "_ws2sort", "_es", "_es2sort", "_em"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    return db


def category_from(destination: str) -> str:
    for part in Path(destination).parts:
        if part in CATEGORY_NAMES or (part.startswith("_w") and part[2:].isdigit()):
            return part
    return ""


def plan_items(path: Path) -> tuple[str, list[dict[str, object]]]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    items: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source, delimiter="\t"):
            item_id = (row.get("hash") or row.get("id") or "").strip()
            if not item_id:
                continue
            action = (row.get("action") or "move").strip().lower()
            items.append({
                "id": item_id,
                "title": (row.get("name") or row.get("title") or item_id).strip(),
                "state": "pending" if action in {"move", "add", "pending"} else "held",
                "source": (row.get("source") or "").strip(),
                "destination": (row.get("destination") or "").strip(),
                "category": category_from((row.get("destination") or "").strip()),
                "size": int(row.get("size_bytes") or 0),
                "reason": (row.get("reason") or "").strip(),
            })
    return f"qbt-sort-{digest}", items


def import_plan(db: sqlite3.Connection, plan_path: Path, task: str) -> str:
    run_id, items = plan_items(plan_path)
    timestamp = now()
    with db:
        db.execute(
            "INSERT INTO media_ops_runs(id,task,status,started_at,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET task=excluded.task,updated_at=excluded.updated_at",
            (run_id, task, "running", timestamp, timestamp),
        )
        for item in items:
            db.execute(
                "INSERT INTO media_ops_items(run_id,item_id,title,state,source_path,destination_path,category,size_bytes,reason,error,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'',?,?) "
                "ON CONFLICT(run_id,item_id) DO UPDATE SET title=excluded.title,source_path=excluded.source_path, "
                "destination_path=excluded.destination_path,category=excluded.category,size_bytes=excluded.size_bytes,reason=excluded.reason, "
                "state=CASE WHEN media_ops_items.state IN ('moved','deleted','done') THEN media_ops_items.state ELSE excluded.state END,updated_at=excluded.updated_at",
                (run_id, item["id"], item["title"], item["state"], item["source"], item["destination"], item["category"], item["size"], item["reason"], timestamp, timestamp),
            )
    return run_id


def update_item(db: sqlite3.Connection, run_id: str, item_id: str, state: str, reason: str = "", error: str = "") -> None:
    with db:
        result = db.execute(
            "UPDATE media_ops_items SET state=?,reason=CASE WHEN ?='' THEN reason ELSE ? END,error=?,updated_at=? WHERE run_id=? AND item_id=?",
            (state, reason, reason, error, now(), run_id, item_id),
        )
        if result.rowcount != 1:
            raise ValueError(f"unknown media-sort item {run_id}/{item_id}")
        db.execute("UPDATE media_ops_runs SET updated_at=? WHERE id=?", (now(), run_id))


def record_move(db: sqlite3.Connection, run_id: str, item_id: str, source: str, destination: str) -> None:
    timestamp = now()
    with db:
        result = db.execute(
            "UPDATE media_ops_items SET state='moved',source_path=?,destination_path=?,error='',updated_at=? WHERE run_id=? AND item_id=?",
            (source, destination, timestamp, run_id, item_id),
        )
        if result.rowcount != 1:
            raise ValueError(f"unknown media-sort item {run_id}/{item_id}")
        db.execute(
            "INSERT INTO media_ops_moves(run_id,item_id,source_path,destination_path,indexed,created_at) VALUES(?,?,?,?,0,?) "
            "ON CONFLICT(run_id,item_id) DO UPDATE SET source_path=excluded.source_path,destination_path=excluded.destination_path,indexed=0",
            (run_id, item_id, source, destination, timestamp),
        )
        db.execute("UPDATE media_ops_runs SET updated_at=? WHERE id=?", (timestamp, run_id))


def finish_run(db: sqlite3.Connection, run_id: str, status: str) -> None:
    with db:
        result = db.execute("UPDATE media_ops_runs SET status=?,updated_at=? WHERE id=?", (status, now(), run_id))
        if result.rowcount != 1:
            raise ValueError(f"unknown media-sort run {run_id}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("MEDIA_OPS_DB", DEFAULT_DB)))
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("tsv", type=Path)
    plan.add_argument("--task", default="qbt-sort")
    update = sub.add_parser("update")
    update.add_argument("run_id")
    update.add_argument("item_id")
    update.add_argument("state", choices=("pending", "running", "moved", "deleted", "done", "held", "failed"))
    update.add_argument("--reason", default="")
    update.add_argument("--error", default="")
    move = sub.add_parser("move")
    move.add_argument("run_id")
    move.add_argument("item_id")
    move.add_argument("source")
    move.add_argument("destination")
    finish = sub.add_parser("finish")
    finish.add_argument("run_id")
    finish.add_argument("status", choices=("running", "completed", "partial", "failed", "cancelled"))
    args = parser.parse_args()

    db = connect(args.db)
    try:
        if args.command == "plan":
            print(import_plan(db, args.tsv, args.task))
        elif args.command == "update":
            update_item(db, args.run_id, args.item_id, args.state, args.reason, args.error)
        elif args.command == "move":
            record_move(db, args.run_id, args.item_id, args.source, args.destination)
        elif args.command == "finish":
            finish_run(db, args.run_id, args.status)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Repair a progress-only arrival failure from an exact, current decode receipt."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

import media_integrity_gate as gate
from media_mount_guard import PinnedPaths, preflight


def candidate(db, run, item):
    row = db.execute("""SELECT i.source_path,i.size_bytes,i.file_modified_at,i.active_started_at,
            i.finished_at,i.error,r.status,r.updated_at,r.last_error,i.title,r.finished_at AS run_finished
        FROM media_ops_runs r JOIN media_ops_items i ON r.id=i.run_id
        WHERE r.id=? AND i.item_id=? AND r.task='arrival-decode' AND r.queue_name=?
          AND i.state='failed' AND i.reason='Could not persist decode progress'
          AND i.error='database is locked (5) (SQLITE_BUSY)' AND i.finished_at<>''""",
                     (run, item, run.rsplit("-", 1)[0])).fetchone()
    if not row or row["status"] not in ("running", "partial"):
        raise ValueError("not an eligible arrival progress failure")
    if row["status"] == "partial":
        if not row["run_finished"] or db.execute("""SELECT 1 FROM media_ops_run_steps
                WHERE run_id=? AND finished_at='' LIMIT 1""", (run,)).fetchone():
            raise ValueError("arrival run still active")
        expected = row["title"] + ": could not persist decode progress: " + row["error"]
        if row["last_error"] != expected or db.execute("""SELECT 1 FROM media_ops_items
                WHERE run_id=? AND item_id<>? AND state<>'verified' LIMIT 1""", (run, item)).fetchone():
            raise ValueError("other unresolved results in the run")
    return dict(row)


def receipt(identity, row):
    profile = gate.decode_profile()
    uri = (gate.ROOT / "receipts.sqlite").resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as cache:
        hit = cache.execute("""SELECT r.hash,r.size,r.result FROM file_receipt_identities i
            JOIN receipts r ON r.hash=i.sha256 WHERE i.path=? AND i.device=? AND i.inode=?
            AND i.size=? AND i.mtime_ns=? AND i.ctime_ns=?""", identity).fetchone()
    if not hit or not profile or hit[1] != identity[3] or not gate.valid_cached_receipt(hit[2], hit[0], hit[1], profile):
        raise ValueError("no exact successful receipt")
    data = json.loads(hit[2])
    started = datetime.fromisoformat(row["active_started_at"]).timestamp()
    finished = datetime.fromisoformat(row["finished_at"]).timestamp()
    if (data.get("decode_profile") != profile or data.get("mtime_ns") != identity[4]
            or data.get("path") != identity[0] or not re.fullmatch("[0-9a-f]{64}", hit[0])
            or not started <= data["checked"] <= finished):
        raise ValueError("receipt does not belong to the selected attempt")
    return hit[0]


def reconcile(database, run, item, token=None):
    if not re.fullmatch("arrival-check(-[0-9a-f]{16})?-[0-9a-f]{64}", run) or not re.fullmatch("[0-9a-f]{64}", item):
        raise ValueError("exact arrival run and item IDs required")
    apply = token is not None
    uri = database.resolve(strict=True).as_uri() + ("?mode=rw" if apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = candidate(db, run, item)
        path = Path(row["source_path"])
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid arrival path")
        preflight([path], apply)
        with PinnedPaths([path], write=apply) as pins:
            if path.resolve(strict=True) != path:
                raise ValueError("aliased arrival path")
            source = pins.resolve(path)
            identity = gate.stat_identity(path, source.stat())
            if (not source.is_file() or identity[3] != row["size_bytes"]
                    or identity[4] // 1000000 != row["file_modified_at"]):
                raise ValueError("changed arrival")
            digest = receipt(identity, row)
            evidence = dict(run=run, item=item, identity=identity, sha256=digest, prior=row)
            expected = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            if not apply:
                pins.recheck()
                return dict(evidence, token=expected if row["status"] == "partial" else None)
            if token != expected or row["status"] != "partial":
                raise ValueError("terminal run and matching reviewed plan required")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if candidate(db, run, item) != row:
                    raise ValueError("arrival changed during review")
                now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                note = "Full decode verified from receipt " + digest
                db.execute("""UPDATE media_ops_items SET state='verified',reason=?,error='',updated_at=?
                    WHERE run_id=? AND item_id=?""", (note, now, run, item))
                db.execute("""INSERT INTO media_ops_run_steps
                    (run_id,sequence,phase,status,current_item,activity,started_at,finished_at,updated_at)
                    SELECT ?,coalesce(max(sequence),0)+1,'reconciled','completed',?,?,?,?,?
                    FROM media_ops_run_steps WHERE run_id=?""",
                           (run, row["title"], note + "; prior error: " + row["last_error"], now, now, now, run))
                db.execute("""UPDATE media_ops_runs SET status='completed',phase='completed',activity=?,
                    last_error='',updated_at=? WHERE id=?""", ("All arrivals verified; " + note, now, run))
                pins.recheck()
                if gate.stat_identity(path, source.stat()) != identity:
                    raise ValueError("arrival changed before commit")
            return dict(run=run, item=item, verified=True, sha256=digest)


if __name__ == "__main__":
    mode, filename = sys.argv[1:]
    if mode not in ("plan", "apply"):
        raise SystemExit("expected plan or apply")
    print(json.dumps(reconcile(Path(filename), os.environ["MEDIA_ARRIVAL_RUN"], os.environ["MEDIA_ARRIVAL_ITEM"],
                               os.environ["MEDIA_ARRIVAL_TOKEN"] if mode == "apply" else None)))

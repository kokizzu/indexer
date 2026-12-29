"""Reconcile a false restart using live progress and exact per-attempt receipts."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import reconcile_arrival as repair


def interrupted(db, run, items):
    step = db.execute("""SELECT s.sequence,s.finished_at FROM media_ops_runs r
        JOIN media_ops_run_steps s ON s.run_id=r.id WHERE r.id=? AND r.task='full-video-decode'
        AND r.queue_name='integrity-check' AND r.status='interrupted' AND r.finished_at=''
        AND r.last_error='Run interrupted by Indexer restart'
        AND NOT EXISTS (SELECT 1 FROM media_ops_runs WHERE queue_name=r.queue_name
                        AND status IN ('queued','running'))
        AND s.phase='full-decode' AND s.status='interrupted' AND s.finished_at<>''
        AND s.sequence=(SELECT max(sequence) FROM media_ops_run_steps WHERE run_id=r.id)""", (run,)).fetchone()
    if not step or not items or len(set(items)) != len(items):
        raise ValueError("expected one interrupted integrity run and distinct item IDs")
    rows = []
    for item in items:
        row = db.execute("""SELECT item_id,source_path,size_bytes,file_modified_at,active_started_at,finished_at
            FROM media_ops_items WHERE run_id=? AND item_id=? AND state='failed'
            AND reason='Could not persist decode progress'
            AND error='running media ops item not found: '||run_id||'/'||item_id
            AND active_started_at<>'' AND active_started_at<=? AND finished_at>=?""",
                         (run, item, step["finished_at"], step["finished_at"])).fetchone()
        if not row:
            raise ValueError("not a progress-only failure during this interruption: " + item)
        rows.append(dict(row))
    return dict(step), rows


def progress(db, run):
    return dict(db.execute("""SELECT item_id,media_seconds FROM media_ops_items
        WHERE run_id=? AND state='running' AND media_seconds>0 AND speed_x>0
        AND julianday(updated_at)>julianday('now','-30 seconds')""", (run,)))


def review(database, run, items, token=None):
    apply = token is not None
    uri = database.resolve(strict=True).as_uri() + ("?mode=rw" if apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        step, rows = interrupted(db, run, items)
        paths = [Path(row["source_path"]) for row in rows]
        if any(not p.is_absolute() or ".." in p.parts for p in paths):
            raise ValueError("invalid source path")
        repair.preflight(paths, apply)
        with repair.PinnedPaths(paths, write=apply) as pins:
            def identities():
                pins.recheck()
                return [repair.gate.stat_identity(path, pins.resolve(path).stat()) for path in paths]

            files = identities()
            hashes = []
            for row, identity, path in zip(rows, files, paths):
                if (path.resolve(strict=True) != path or not pins.resolve(path).is_file()
                        or identity[3] != row["size_bytes"] or identity[4] // 1000000 != row["file_modified_at"]):
                    raise ValueError("changed file: " + str(path))
                hashes.append(repair.receipt(identity, row))
            evidence = dict(run=run, step=step, rows=rows, files=files, hashes=hashes)
            expected = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            if not apply:
                return dict(evidence, token=expected)
            if not token or token != expected:
                raise ValueError("reviewed plan required")
            before = progress(db, run)
            if not before:
                raise ValueError("no advancing worker")
            time.sleep(5)
            if identities() != files:
                raise ValueError("file changed during review")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if interrupted(db, run, items) != (step, rows):
                    raise ValueError("queue changed")
                if not any(k in before and sec > before[k] for k, sec in progress(db, run).items()):
                    raise ValueError("no advancing worker")
                now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                note = f"Live worker confirmed; restored {len(items)} full decode receipts after progress reset"
                for item, digest in zip(items, hashes):
                    db.execute("""UPDATE media_ops_items SET state='verified',error='',reason=?,updated_at=?
                        WHERE run_id=? AND item_id=?""", ("Verified from receipt " + digest, now, run, item))
                db.execute("""UPDATE media_ops_runs SET status='running',phase='full-decode',
                    activity=?,last_error='',updated_at=? WHERE id=?""", (note, now, run))
                db.execute("""INSERT INTO media_ops_run_steps
                    (run_id,sequence,phase,status,activity,started_at,updated_at)
                    VALUES (?,?,'full-decode','running',?,?,?)""", (run, step["sequence"]+1, note, now, now))
                pins.recheck()
            return dict(run=run, verified=items)


if __name__ == "__main__":
    mode, filename = sys.argv[1:]
    if mode not in ("plan", "apply"):
        raise SystemExit("expected plan or apply")
    print(json.dumps(review(Path(filename), os.environ["MEDIA_OPS_RUN_ID"],
                            os.environ["MEDIA_REPAIR_ITEMS"].split(","),
                            os.environ["MEDIA_REPAIR_TOKEN"] if mode == "apply" else None)))

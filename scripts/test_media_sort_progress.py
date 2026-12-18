import csv
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.media_sort_progress import connect, finish_run, import_plan, record_move, update_item


class MediaSortProgressTest(unittest.TestCase):
    def test_plan_import_preserves_applied_state_and_records_move(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plan = root / "plan.tsv"
            with plan.open("w", encoding="utf-8", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=("action", "hash", "name", "source", "destination", "operation", "reason"), delimiter="\t")
                writer.writeheader()
                writer.writerow({"action": "move", "hash": "hash-1", "name": "Show S01E01", "source": "/incoming/e01.mkv", "destination": "/media/_ws/Show S01/e01.mkv", "reason": "route"})
                writer.writerow({"action": "skip", "hash": "hash-2", "name": "Unknown title", "source": "/incoming/unknown", "destination": "", "reason": "unmapped"})
            db = connect(root / "progress.sqlite")
            run_id = import_plan(db, plan, "qbt-sort")
            update_item(db, run_id, "hash-1", "running")
            record_move(db, run_id, "hash-1", "/incoming/e01.mkv", "/media/_ws/Show S01/e01.mkv")
            import_plan(db, plan, "qbt-sort")
            finish_run(db, run_id, "partial")
            moved = db.execute("SELECT state,category FROM media_ops_items WHERE run_id=? AND item_id='hash-1'", (run_id,)).fetchone()
            held = db.execute("SELECT state FROM media_ops_items WHERE run_id=? AND item_id='hash-2'", (run_id,)).fetchone()
            pending_sync = db.execute("SELECT COUNT(*) FROM media_ops_moves WHERE indexed=0").fetchone()[0]
            status = db.execute("SELECT status FROM media_ops_runs WHERE id=?", (run_id,)).fetchone()[0]
            self.assertEqual(tuple(moved), ("moved", "_ws"))
            self.assertEqual(held[0], "held")
            self.assertEqual(pending_sync, 1)
            self.assertEqual(status, "partial")
            db.close()


if __name__ == "__main__":
    unittest.main()

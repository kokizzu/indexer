import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import media_integrity_gate as gate
import reconcile_arrival as repair


class ArrivalReconciliation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "Episode 13.mkv"
        self.path.write_bytes(b"example")
        self.db = root / "progress.sqlite"
        self.run = "arrival-check-" + "a" * 64
        self.item = "b" * 64
        s = self.path.stat()
        with sqlite3.connect(self.db) as db:
            db.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
            db.execute("""INSERT INTO media_ops_runs
                (id,task,queue_name,status,started_at,updated_at,finished_at,last_error)
                VALUES (?,'arrival-decode','arrival-check','partial','start','end','end',?)""",
                       (self.run, self.path.name + ": could not persist decode progress: database is locked (5) (SQLITE_BUSY)"))
            db.execute("""INSERT INTO media_ops_items
                (run_id,item_id,title,state,source_path,size_bytes,file_modified_at,created_at,updated_at,
                 active_started_at,finished_at,reason,error)
                VALUES (?,?,?,'failed',?,?,?,'start','end','2026-01-01T00:00:00Z','2026-01-01T01:00:00Z',
                 'Could not persist decode progress','database is locked (5) (SQLITE_BUSY)')""",
                       (self.run, self.item, self.path.name, str(self.path), s.st_size, s.st_mtime_ns // 1000000))
        digest = "d" * 64
        data = dict(path=str(self.path), size=s.st_size, mtime_ns=s.st_mtime_ns, sha256=digest,
                    decode_exit=0, decode_profile="profile", checked=1767225601,
                    probe={"streams": [{"codec_type": "video"}]})
        with sqlite3.connect(root / "receipts.sqlite") as db:
            gate.ensure_receipt_schema(db)
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (digest, s.st_size, json.dumps(data)))
            gate.remember_file_identity(db, self.path, s, digest)
        for m in (patch.object(gate, "ROOT", root), patch.object(gate, "decode_profile", return_value="profile"),
                  patch.object(repair, "PinnedPaths"), patch.object(repair, "preflight")):
            m.start()
            self.addCleanup(m.stop)
        self.pin = repair.PinnedPaths.return_value.__enter__.return_value
        self.pin.resolve.return_value = self.path

    def review(self, token=None):
        return repair.reconcile(self.db, self.run, self.item, token)

    def test_interrupted_live_integrity(self):
        import reconcile_live_integrity as live
        with sqlite3.connect(self.db) as db:
            db.execute("""UPDATE media_ops_runs SET task='full-video-decode',queue_name='integrity-check',
                status='interrupted',phase='interrupted',last_error='Run interrupted by Indexer restart',finished_at=''""")
            db.execute("""UPDATE media_ops_items SET error='running media ops item not found: '||run_id||'/'||item_id""")
            db.execute("""INSERT INTO media_ops_run_steps
                (run_id,sequence,phase,status,started_at,updated_at,finished_at)
                VALUES (?,1,'full-decode','interrupted','start','end','2026-01-01T00:00:01Z')""", (self.run,))
        plan = live.review(self.db, self.run, [self.item])
        with self.assertRaisesRegex(ValueError, "advancing"):
            live.review(self.db, self.run, [self.item], plan["token"])
        with patch.object(live, "progress", side_effect=[{"other": 1}, {"other": 2}]), patch.object(live.time, "sleep"):
            live.review(self.db, self.run, [self.item], plan["token"])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT status FROM media_ops_runs").fetchone(), ("running",))
            self.assertEqual(db.execute("SELECT state FROM media_ops_items").fetchone(), ("verified",))
        with self.assertRaises(ValueError):
            live.review(self.db, self.run, [self.item])

    def test_exact_pass_only_once(self):
        plan = self.review()
        with self.assertRaises(ValueError):
            self.review("bad")
        self.review(plan["token"])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT state FROM media_ops_items").fetchone(), ("verified",))
            self.assertEqual(db.execute("SELECT status FROM media_ops_runs").fetchone(), ("completed",))
            self.assertIn("SQLITE_BUSY", db.execute("SELECT activity FROM media_ops_run_steps").fetchone()[0])
        with self.assertRaises(ValueError):
            self.review(plan["token"])

    def test_reject_changed_file(self):
        token = self.review()["token"]
        self.path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.review(token)

    def test_reject_running_or_unrelated_errors(self):
        token = self.review()["token"]
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE media_ops_runs SET status='running'")
        self.assertIsNone(self.review()["token"])
        with self.assertRaises(ValueError):
            self.review(token)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE media_ops_runs SET status='partial'")
            db.execute("UPDATE media_ops_items SET reason='Full decode failed'")
        with self.assertRaises(ValueError):
            self.review()

    def test_stale_receipt_and_open_step(self):
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE media_ops_items SET active_started_at='2026-01-01T00:01:00Z'")
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.review()
        with sqlite3.connect(self.db) as db:
            db.execute("""INSERT INTO media_ops_run_steps
                (run_id,sequence,phase,status,started_at,updated_at)
                VALUES (?,1,'full-decode','running','start','start')""", (self.run,))
        with self.assertRaisesRegex(ValueError, "still active"):
            self.review()

    def test_mount_change_rolls_back(self):
        token = self.review()["token"]
        self.pin.recheck.side_effect = RuntimeError("mount changed")
        with self.assertRaises(RuntimeError):
            self.review(token)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT state FROM media_ops_items").fetchone(), ("failed",))


if __name__ == "__main__":
    unittest.main()

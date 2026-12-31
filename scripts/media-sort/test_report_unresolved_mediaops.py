#!/usr/bin/env python3
"""Regression tests for the read-only unresolved Media Ops report."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib


SCRIPT = Path(__file__).with_name("report_unresolved_mediaops.py")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class UnresolvedMediaOpsReportTests(unittest.TestCase):
    def test_priority_snapshot_tracks_dispatch_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.executescript("""
                    UPDATE media_ops_runs SET queue_name='integrity-check', task='full-video-decode'
                        WHERE id='live-run';
                    CREATE TABLE media_ops_integrity_priority(run_id,item_id,PRIMARY KEY(run_id,item_id));
                    INSERT INTO media_ops_integrity_priority VALUES ('live-run','pending-1'),('other','running-1');
                """)
            env = dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="live-run", MEDIA_REVIEW_PRIORITIES="1")
            for state in ("pending", "running", "verified"):
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE media_ops_items SET state=? WHERE item_id='pending-1'", (state,))
                before = digest(path)
                result = subprocess.run([sys.executable, str(SCRIPT), str(path)], env=env,
                                        check=True, capture_output=True, text=True)
                self.assertEqual(before, digest(path))
                data = json.loads(result.stdout)
                self.assertEqual(data["counts"]["by_state"], {state: 1})
                self.assertEqual(data["items"][0]["item_id"], "pending-1")

    def test_pending_move_candidates_match_only_direct_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.executescript("""
                    UPDATE media_ops_runs SET queue_name='integrity-check' WHERE id='live-run';
                    UPDATE media_ops_items SET source_path='/as/Series [46of_w0]/E32.mkv' WHERE run_id='live-run';
                    INSERT INTO media_ops_runs VALUES
                        ('external-path-1','external-path-change','index-sync','completed','1','2');
                    CREATE TABLE media_ops_moves(run_id,item_id,source_path,destination_path,indexed,created_at);
                    INSERT INTO media_ops_moves VALUES
                        ('external-path-1','reconcile','/as/Series [46of_w0]','/as/Series [47of_w0]',1,'3');
                """)
            env = dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="live-run", MEDIA_REVIEW_MOVES="1")

            def read():
                before = digest(path)
                result = subprocess.run([sys.executable, str(SCRIPT), str(path)], env=env,
                                        check=True, capture_output=True, text=True)
                self.assertEqual(before, digest(path))
                return json.loads(result.stdout)

            result = read()
            self.assertEqual(result["pending"], 1)
            self.assertEqual(result["matches"][0]["item_ids"], ["pending-1"])
            self.assertEqual(result["matches"][0]["run_id"], "external-path-1")
            with sqlite3.connect(path) as db:
                db.executescript("""
                    INSERT INTO media_ops_runs VALUES
                        ('external-path-2','external-path-change','index-sync','completed','4','5');
                    INSERT INTO media_ops_moves VALUES
                        ('external-path-2','reconcile','/as/Series [47of_w0]','/as/Series [48of_w0]',1,'5');
                """)
            self.assertEqual(read()["matches"][0]["successors"][0]["run_id"], "external-path-2")
            with sqlite3.connect(path) as db:
                db.execute("UPDATE media_ops_moves SET destination_path='/as/Series [46of_w0]' WHERE created_at='5'")
            self.assertTrue(read()["matches"][0]["ambiguous"])
            for change in ("indexed=0", "indexed=1,source_path='/as'"):
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE media_ops_moves SET " + change)
                self.assertEqual(read()["matches"], [])

    def test_scoped_arrival_failure_excludes_unrelated_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE media_ops_runs SET task='arrival-decode', "
                           "queue_name='arrival-check-volume' WHERE id='old-run'")
            before = digest(path)
            for filters in ({"MEDIA_REVIEW_STATE": "failed"}, {"MEDIA_REVIEW_TITLES": "offline"}):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), str(path)], text=True, capture_output=True,
                    check=True, env=dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="old-run", **filters),
                )
                self.assertEqual([i["item_id"] for i in json.loads(result.stdout)["items"]], ["failed-1"])
            self.assertEqual(digest(path), before)

    def test_history_matches_exact_filename_on_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE media_ops_path_changes (
                        run_id, item_id, source_path, destination_path, indexed, created_at
                    );
                    INSERT INTO media_ops_path_changes VALUES
                        ('old-run','a','/src/E11.mkv','/dst/other.mkv',1,'3'),
                        ('old-run','b','/x','/dst/E11.mkv',0,'4'),
                        ('old-run','c','/src/NOT-E11.mkv','',1,'1');
                """)
            before = digest(path)
            result = subprocess.run([sys.executable, str(SCRIPT), str(path)],
                                    env=dict(os.environ, MEDIA_REVIEW_FILENAME="E11.mkv"),
                                    check=True, capture_output=True, text=True)
            self.assertEqual([r["item_id"] for r in json.loads(result.stdout)["history"]], ["a", "b"])
            self.assertEqual(before, digest(path))

    def make_database(self, path: Path) -> None:
        with sqlite3.connect(path) as database:
            database.executescript("""
                CREATE TABLE media_ops_runs (
                    id TEXT PRIMARY KEY,
                    task TEXT NOT NULL,
                    queue_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE media_ops_items (
                    run_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    state TEXT NOT NULL,
                    source_path TEXT NOT NULL DEFAULT '',
                    destination_path TEXT NOT NULL DEFAULT '',
                    destination_scope TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, item_id)
                );
                INSERT INTO media_ops_runs VALUES
                    ('old-run', 'completed-qbt-sort', 'qbt-sort', 'partial', '1', '2'),
                    ('live-run', 'audit', 'default', 'running', '3', '4');
                INSERT INTO media_ops_items VALUES
                    ('old-run', 'held-1', 'Alias Hold', 'held', '/library/alias', '', '', 'anime', 10, 'ambiguous alias', '', '1', '2'),
                    ('old-run', 'failed-1', 'Offline Hold', 'failed', '/offline/path', '', '', 'western', 20, '', 'mount unavailable', '1', '2'),
                    ('live-run', 'pending-1', 'Pending Review', 'pending', '/library/pending', '', '', 'anime', 30, 'awaiting check', '', '3', '4'),
                    ('live-run', 'running-1', 'Active Review', 'running', '/library/active', '', '', 'anime', 40, '', '', '3', '4'),
                    ('old-run', 'moved-1', 'Resolved Move', 'moved', '/old', '/new', '/new', 'anime', 50, '', '', '1', '2'),
                    ('old-run', 'deleted-1', 'Resolved Delete', 'deleted', '/gone', '', '', 'anime', 60, '', '', '1', '2');
            """)

    def test_reports_only_unresolved_rows_across_all_runs_without_mutating_database(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "progress.sqlite"
            self.make_database(database_path)
            before = digest(database_path)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(database_path)],
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["counts"]["items"], 4)
            self.assertEqual(report["counts"]["by_state"], {
                "failed": 1, "held": 1, "pending": 1, "running": 1,
            })
            self.assertEqual(
                {(item["run_id"], item["item_id"], item["state"]) for item in report["items"]},
                {
                    ("old-run", "held-1", "held"),
                    ("old-run", "failed-1", "failed"),
                    ("live-run", "pending-1", "pending"),
                    ("live-run", "running-1", "running"),
                },
            )
            self.assertEqual(
                next(item for item in report["items"] if item["item_id"] == "failed-1")["error"],
                "mount unavailable",
            )
            self.assertEqual(digest(database_path), before)

    def test_historical_failure_requires_matching_size_and_unambiguous_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.executescript("""
                    UPDATE media_ops_runs SET queue_name='integrity-check';
                    CREATE TABLE file_receipt_identities(path, size, sha256);
                    CREATE TABLE decode_diagnostics(hash, stage, exit_code, content_zlib, uncompressed_bytes, sha256);
                    CREATE TABLE receipts(hash, size, result);
                    INSERT INTO file_receipt_identities VALUES
                        ('/offline/path',20,'a'),('/offline/path',21,'b');
                """)
                raw = b"Error while decoding"
                db.execute("INSERT INTO receipts VALUES ('a',20,?)", (json.dumps({
                    "sha256": "a", "size": 20, "decode_exit": 0,
                    "probe": {"streams": [{"codec_type": "video"}]},
                }),))
                db.execute("INSERT INTO decode_diagnostics VALUES ('a','decode',0,?,?,?)",
                           (zlib.compress(raw), len(raw), hashlib.sha256(raw).hexdigest()))
            for expected in (["decode:0:error while decoding"], ["ambiguous"]):
                before = digest(path)
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), str(path)], text=True, capture_output=True,
                    env=dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="old-run",
                             MEDIA_REVIEW_STATE="failed", MEDIA_REVIEW_RECEIPTS=str(path)),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                item = json.loads(result.stdout)["items"][0]
                self.assertEqual(item["historical_diagnostics"], expected)
                self.assertEqual(item["historical_decode"],
                                 "ambiguous" if expected == ["ambiguous"] else "pass-needs-identity")
                self.assertEqual(item["state"], "failed")
                self.assertEqual(digest(path), before)
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE file_receipt_identities SET size=20")

    def test_scoped_pass_hints_leave_state_and_active_rows_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.executescript("""
                    UPDATE media_ops_runs SET queue_name='integrity-check';
                    CREATE TABLE file_receipt_identities(path, size, sha256);
                    CREATE TABLE receipts(hash, size, result);
                    INSERT INTO file_receipt_identities VALUES
                        ('/library/pending',30,'a'),('/library/pending',31,'b');
                """)
                db.execute("INSERT INTO receipts VALUES ('a',30,?)", (json.dumps({
                    "sha256": "a", "size": 30, "decode_exit": 0,
                    "probe": {"streams": [{"codec_type": "video"}]},
                }),))
            for expected in ("pass-needs-identity", "no-pass", "ambiguous"):
                before = digest(path)
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), str(path)], text=True, capture_output=True,
                    env=dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="live-run",
                             MEDIA_REVIEW_TITLES="/library/", MEDIA_REVIEW_RECEIPTS=str(path)),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                active, pending = json.loads(result.stdout)["items"]
                self.assertNotIn("historical_decode", active)
                self.assertEqual(pending["state"], "pending")
                self.assertEqual(pending["historical_decode"], expected)
                self.assertEqual(digest(path), before)
                with sqlite3.connect(path) as db:
                    if expected == "pass-needs-identity":
                        db.execute("UPDATE receipts SET result='{}'")
                    else:
                        db.execute("UPDATE file_receipt_identities SET size=30")

    def test_moved_receipts_are_hints_not_playback_verdicts(self):
        from report_unresolved_mediaops import annotate_receipts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.sqlite"
            name = "[celery] Zoku Sayonara Zetsubou Sensei - E03 BD 1080p.mkv"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE file_receipt_identities(path, size, sha256);
                    CREATE TABLE receipts(hash, size, result);
                """)
                db.execute("INSERT INTO receipts VALUES ('a',30,?)", (json.dumps({
                    "sha256": "a", "size": 30, "decode_exit": 0, "probe": {"streams": [{"codec_type": "video"}]},
                }),))
                db.executemany("INSERT INTO file_receipt_identities VALUES (?,?,?)", [
                    ("/old=check/" + name, 30, "a"), ("/old/" + name, 30, "a"),
                    ("/old/" + name, 31, "b"), ("/old/E03.mkv", 30, "a"),
                    ("/old/not" + name, 30, "b"),
                ])
            items = [dict(source_path="/new/" + n, state="pending", size_bytes=30)
                     for n in (name, "E03.mkv", "Different Series E03.mkv")]
            before = digest(path)
            annotate_receipts(path, items, pending=True)
            self.assertEqual([i["historical_decode"] for i in items],
                             ["moved-pass-needs-hash", "no-pass", "no-pass"])
            self.assertEqual(digest(path), before)
            with sqlite3.connect(path) as db:
                db.execute("INSERT INTO file_receipt_identities VALUES (?,30,'b')", ("/other/" + name,))
            annotate_receipts(path, items, pending=True)
            self.assertEqual(items[0]["historical_decode"], "ambiguous")
            self.assertTrue(all(i["state"] == "pending" for i in items))

    def test_legacy_receipt_without_identity_requires_hash(self):
        from report_unresolved_mediaops import annotate_receipts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.sqlite"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE file_receipt_identities(path, size, sha256);
                    CREATE TABLE receipts(hash, size, result);
                """)
                db.execute("INSERT INTO receipts VALUES ('a',584560452,?)", (json.dumps({
                    "sha256": "a", "size": 584560452, "decode_exit": 0,
                    "probe": {"streams": [{"codec_type": "video"}]},
                }),))
                db.execute("INSERT INTO receipts VALUES ('b',405973283,'{}')")
            items = [dict(source_path=f"/new/Nocturne.S01E{ep}.720p.mkv", state="pending",
                          size_bytes=size) for ep, size in [(1, 584560452), (9, 405973283)]]
            before = digest(path)
            annotate_receipts(path, items, pending=True)
            self.assertEqual(items[0]["historical_decode"], "no-pass")
            annotate_receipts(path, items, pending=True, by_size=True)
            self.assertEqual([i["historical_decode"] for i in items],
                             ["size-only-needs-hash", "no-pass"])
            self.assertTrue(all(i["state"] == "pending" for i in items))
            self.assertEqual(digest(path), before)

    def test_failed_integrity_only_in_selected_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE media_ops_runs SET queue_name='integrity-check'")
                db.execute("UPDATE media_ops_items SET state='failed' WHERE item_id='running-1'")
            before = digest(path)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path)], text=True, capture_output=True,
                env=dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="live-run", MEDIA_REVIEW_STATE="failed"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([i["item_id"] for i in json.loads(result.stdout)["items"]], ["running-1"])
            self.assertEqual(digest(path), before)

    def test_integrity_lookup_includes_completed_and_matches_literal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "progress.sqlite"
            self.make_database(path)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE media_ops_runs SET queue_name='integrity-check' WHERE id='live-run'")
                db.execute("UPDATE media_ops_items SET source_path='/_as-new/Test_1/E01.mkv', state='verified' WHERE item_id='pending-1'")
                db.execute("UPDATE media_ops_items SET source_path='/_as-new/TestX1/E02.mkv' WHERE item_id='running-1'")
            before = digest(path)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path)], text=True, capture_output=True,
                env=dict(os.environ, MEDIA_REVIEW_INTEGRITY_RUN="live-run", MEDIA_REVIEW_TITLES="other|test_1"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["counts"]["by_state"], {"verified": 1})
            self.assertEqual(digest(path), before)

    def test_missing_database_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "missing.sqlite"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(database_path)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(database_path.exists())


if __name__ == "__main__":
    unittest.main()

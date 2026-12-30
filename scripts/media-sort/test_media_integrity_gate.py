#!/usr/bin/env python3
"""Focused tests for live full-decode progress reporting."""

import contextlib
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import tempfile
import time
import zlib
from unittest.mock import patch

import media_mount_guard


SCRIPT = Path(__file__).with_name("media_integrity_gate.py")
SPEC = importlib.util.spec_from_file_location("media_integrity_gate_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def main() -> None:
    # Upgrade a populated legacy database without changing same-size candidates.
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE receipts(hash TEXT PRIMARY KEY,size INTEGER,result TEXT)")
        db.executemany("INSERT INTO receipts VALUES(?,?,?)",
                       ((str(i), i // 2, "x" * 512) for i in range(30000)))
        query = "SELECT size,result FROM receipts WHERE size=?"

        def sample():
            started = time.perf_counter()
            rows = [db.execute(query, (size,)).fetchall() for size in range(14990, 15010)]
            return rows, time.perf_counter() - started

        before, baseline = sample()
        MODULE.ensure_receipt_schema(db)
        MODULE.ensure_receipt_schema(db)
        after, indexed = sample()
        assert before == after and len(after[0]) == 2 and not after[-1]
        plan = db.execute("EXPLAIN QUERY PLAN " + query, (14990,)).fetchone()[3]
        print(f"20 receipt lookups: legacy={baseline:.6f}s upgraded={indexed:.6f}s {plan}")
        assert "SEARCH receipts" in plan, plan

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        first = root / "Series S01E03.mkv"
        second = root / "library" / first.name
        second.parent.mkdir()
        for path in (first, second):
            path.write_bytes(b"same")
        key = MODULE.decode_work_key(first, first.stat())
        assert key == MODULE.decode_work_key(second, second.stat())
        assert MODULE.decode_work_key(root / "01.mkv", first.stat()) != MODULE.decode_work_key(
            second.parent / "01.mkv", second.stat()
        )
        previous = MODULE.ROOT, MODULE._decode_uncached
        MODULE.ROOT = root / "receipts"
        calls = []

        def simulate_decode(path, before, digest, *args):
            calls.append(path)
            receipt = dict(sha256=digest, size=before.st_size, decode_exit=0,
                           probe={"streams": [{"codec_type": "video"}]})
            with sqlite3.connect(MODULE.ROOT / "receipts.sqlite") as db:
                db.execute("INSERT INTO receipts VALUES (?,?,?)",
                           (digest, before.st_size, json.dumps(receipt)))
                MODULE.remember_file_identity(db, path, before, digest)
            return digest

        MODULE._decode_uncached = simulate_decode
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(MODULE.verify, (first, second)))
            assert len(calls) == 1 and results[0] == results[1]
            second.write_bytes(b"diff")
            assert MODULE.verify(second) != results[0] and len(calls) == 2
        finally:
            MODULE.ROOT, MODULE._decode_uncached = previous

    assert MODULE.ffmpeg_decode_options() == [
        "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-threads", "1",
        "-filter_threads", "1", "-filter_complex_threads", "1", "-err_detect", "explode",
    ]

    with tempfile.TemporaryDirectory() as temp:
        old_root = MODULE.ROOT
        MODULE.ROOT = Path(temp) / "receipts"
        active_by_device = {}
        max_by_device = {}
        state_lock = threading.Lock()

        def same_device_task():
            with MODULE.device_decode_slot(0x89):
                with state_lock:
                    active_by_device[0x89] = active_by_device.get(0x89, 0) + 1
                    max_by_device[0x89] = max(max_by_device.get(0x89, 0), active_by_device[0x89])
                time.sleep(0.05)
                with state_lock:
                    active_by_device[0x89] -= 1

        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(same_device_task) for _ in range(4)]
                for future in futures:
                    future.result(timeout=3)
            assert max_by_device[0x89] == 1, max_by_device

            both_devices_inside = threading.Barrier(2)

            def different_device_task(device):
                with MODULE.device_decode_slot(device):
                    both_devices_inside.wait(timeout=3)

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(different_device_task, device) for device in (0x89, 0x94)]
                for future in futures:
                    future.result(timeout=4)
        finally:
            MODULE.ROOT = old_root

    assert MODULE.format_progress(
        {"out_time_us": "5000000", "speed": "1.5x", "progress": "continue"}, 10
    ) == "50% time=5s speed=1.5x"
    assert MODULE.format_progress({"out_time": "00:00:10.000", "progress": "end"}, 10) == "100% time=10s"
    subtitle_summary = MODULE.subtitle_stream_summary({
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "kor"}},
            {
                "index": 2,
                "codec_type": "subtitle",
                "codec_name": "ass",
                "tags": {"language": "eng", "title": "English"},
                "disposition": {"default": 1, "forced": 0},
            },
            {"index": 3, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "jpn"}},
        ]
    })
    assert len(subtitle_summary["subtitle_streams"]) == 2
    assert [stream["index"] for stream in subtitle_summary["english_subtitle_streams"]] == [2]

    english_title_only = MODULE.subtitle_stream_summary({
        "streams": [{"index": 0, "codec_type": "subtitle", "tags": {"title": "English Forced"}}]
    })
    assert [stream["index"] for stream in english_title_only["english_subtitle_streams"]] == [0]

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        progress = root / "decode.progress"
        source = root / "sample.mkv"
        source.touch()
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys,time; "
            "Path(sys.argv[1]).write_text('out_time=00:00:05.000000\\nspeed=2.0x\\nprogress=continue\\n'); "
            "sys.stderr.buffer.write(b'diagnostic sample\\n'); sys.stderr.flush(); time.sleep(0.2)",
            str(progress),
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = MODULE.run_ffmpeg_with_progress(
                command,
                progress,
                source,
                10,
                timeout=3,
                report_interval=0,
                poll_interval=0.02,
            )
        assert result.returncode == 0
        assert result.stderr == b"diagnostic sample\n"
        assert not progress.exists()
        assert not (root / "decode.log").exists()
        assert "FULL DECODE PROGRESS 50% time=5s speed=2.0x" in output.getvalue()
        assert str(source) in output.getvalue()

    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "single.mkv"
        source.touch()
        original_verify = MODULE.verify
        original_preflight = media_mount_guard.preflight
        original_pinned_paths = media_mount_guard.PinnedPaths
        calls = {}

        class FakePinnedPaths:
            def __init__(self, paths, write=False):
                calls["paths"] = list(paths)
                calls["write"] = write
                self.fds = {str(source.parent): 17}

            def __enter__(self):
                return self

            def resolve(self, path):
                return Path("/proc/self/fd/17") / Path(path).name

            def recheck(self):
                calls["rechecked"] = True

            def __exit__(self, *_args):
                return None

        def fake_verify(path, **kwargs):
            calls["verify_path"] = path
            calls["read_path"] = kwargs.get("read_path")
            calls["pass_fds"] = kwargs.get("pass_fds")
            return "a" * 64

        MODULE.verify = fake_verify
        media_mount_guard.preflight = lambda *_args, **_kwargs: []
        media_mount_guard.PinnedPaths = FakePinnedPaths
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                result = MODULE.main([str(SCRIPT), "verify", str(source)])
        finally:
            MODULE.verify = original_verify
            media_mount_guard.preflight = original_preflight
            media_mount_guard.PinnedPaths = original_pinned_paths
        assert result == 0
        assert "FULL DECODE VERIFIED" in output.getvalue()
        assert str(source) in output.getvalue()
        assert calls["paths"] == [str(source)] and calls["write"] is False
        assert calls["verify_path"] == str(source)
        assert str(calls["read_path"]) == f"/proc/self/fd/17/{source.name}"
        assert calls["pass_fds"] == (17,) and calls["rechecked"] is True

    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "pinned.mkv"
        source.touch()
        old_verify = MODULE.verify
        old_preflight = media_mount_guard.preflight
        old_pinned_paths = media_mount_guard.PinnedPaths
        calls = {}

        class FakePinnedPaths:
            def __init__(self, paths, write=False):
                calls["paths"] = list(paths)
                calls["write"] = write
                self.fds = {str(source.parent): 17}

            def __enter__(self):
                return self

            def resolve(self, path):
                return Path("/proc/self/fd/17") / Path(path).name

            def recheck(self):
                calls["rechecked"] = True

            def __exit__(self, *_args):
                return None

        def fake_verify(path, **kwargs):
            calls["verify_path"] = path
            calls["read_path"] = kwargs.get("read_path")
            calls["pass_fds"] = kwargs.get("pass_fds")
            return "b" * 64

        MODULE.verify = fake_verify
        media_mount_guard.preflight = lambda paths, write=False: calls.setdefault("preflight", (list(paths), write))
        media_mount_guard.PinnedPaths = FakePinnedPaths
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                result = MODULE.main([str(SCRIPT), "verify-pinned", str(source)])
        finally:
            MODULE.verify = old_verify
            media_mount_guard.preflight = old_preflight
            media_mount_guard.PinnedPaths = old_pinned_paths
        assert result == 0
        assert calls["preflight"] == ([str(source)], False)
        assert calls["paths"] == [str(source)] and calls["write"] is False
        assert calls["verify_path"] == str(source)
        assert str(calls["read_path"]) == f"/proc/self/fd/17/{source.name}"
        assert calls["pass_fds"] == (17,) and calls["rechecked"] is True

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        original = root / "original.ogm"
        pinned = root / "pinned.ogm"
        original.write_bytes(b"original-placeholder")
        pinned.write_bytes(b"OggS-pinned-media")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_input_options = MODULE.input_options
        old_run = MODULE.subprocess.run
        old_ffmpeg = MODULE.run_ffmpeg_with_progress
        calls = {}

        def fake_input_options(path):
            calls["input_options"] = str(path)
            return ["-f", "ogg"]

        def fake_run(command, **_kwargs):
            calls["probe_command"] = command
            return type("ProbeResult", (), {
                "stdout": json.dumps({
                    "streams": [{"codec_type": "video", "codec_name": "theora", "index": 0}],
                    "format": {"format_name": "ogg", "duration": "1"},
                })
            })()

        def fake_ffmpeg(command, *_args, **_kwargs):
            calls["decode_command"] = command
            return MODULE.subprocess.CompletedProcess(command, 0, b"", b"")

        MODULE.ROOT = cache
        MODULE.input_options = fake_input_options
        MODULE.subprocess.run = fake_run
        MODULE.run_ffmpeg_with_progress = fake_ffmpeg
        try:
            MODULE._verify_locked(original, pinned.stat(), MODULE.content_hash(pinned), pinned)
        finally:
            MODULE.ROOT = old_root
            MODULE.input_options = old_input_options
            MODULE.subprocess.run = old_run
            MODULE.run_ffmpeg_with_progress = old_ffmpeg
        assert calls["input_options"] == str(pinned)
        with sqlite3.connect(cache / "receipts.sqlite") as db:
            receipt = json.loads(db.execute("SELECT result FROM receipts").fetchone()[0])
            assert receipt["work_key"] == MODULE.decode_work_key(original, pinned.stat())
            assert receipt["decode_exit"] == 0
        assert calls["probe_command"][-1] == str(pinned)
        assert str(pinned) in calls["decode_command"]
        assert calls["decode_command"][:len(MODULE.ffmpeg_decode_options())] == MODULE.ffmpeg_decode_options()

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "chapter-warning.mp4"
        source.write_bytes(b"chapter-warning-media")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_profile = getattr(MODULE, "decode_profile", None)
        old_run = MODULE.subprocess.run
        old_ffmpeg = MODULE.run_ffmpeg_with_progress
        old_input_options = MODULE.input_options
        MODULE.ROOT = cache
        MODULE.decode_profile = lambda: "test-profile-v1"
        MODULE.input_options = lambda _path: []
        calls = []

        def fake_probe(command, **_kwargs):
            return type("ProbeResult", (), {
                "stdout": json.dumps({
                    "streams": [
                        {"codec_type": "video", "codec_name": "h264", "index": 0},
                        {"codec_type": "audio", "codec_name": "aac", "index": 1},
                    ],
                    "format": {
                        "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                        "duration": "1",
                    },
                })
            })()

        def fake_ffmpeg(command, *_args, **_kwargs):
            calls.append(command)
            if "-ignore_chapters" not in command:
                return MODULE.subprocess.CompletedProcess(
                    command, 0, b"", b"[mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] Referenced QT chapter track not found\n",
                )
            return MODULE.subprocess.CompletedProcess(command, 0, b"", b"")

        MODULE.subprocess.run = fake_probe
        MODULE.run_ffmpeg_with_progress = fake_ffmpeg
        try:
            digest = MODULE.content_hash(source)
            MODULE._verify_locked(source, source.stat(), digest, source)
        finally:
            MODULE.ROOT = old_root
            MODULE.subprocess.run = old_run
            MODULE.run_ffmpeg_with_progress = old_ffmpeg
            MODULE.input_options = old_input_options
            if old_profile is None:
                del MODULE.decode_profile
            else:
                MODULE.decode_profile = old_profile
        assert len(calls) == 1, len(calls)
        assert calls[0].index("-ignore_chapters") < calls[0].index("-i")

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "cached.mkv"
        source.write_bytes(b"verified media bytes")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        MODULE.ROOT = cache
        stat = source.stat()
        digest = "a" * 64
        receipt = {
            "path": str(source),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "sha256": digest,
            "decode_exit": 0,
            "probe": {"streams": [{"codec_type": "video"}]},
        }
        db = cache / "receipts.sqlite"
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE receipts(hash TEXT PRIMARY KEY,size INTEGER,result TEXT)")
            connection.execute(
                "INSERT INTO receipts VALUES (?,?,?)", (digest, stat.st_size, json.dumps(receipt))
            )
            connection.execute(
                """CREATE TABLE file_receipt_identities (
                    path TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY(path, device, inode, size, mtime_ns, ctime_ns)
                )"""
            )
            connection.execute(
                "INSERT INTO file_receipt_identities VALUES (?,?,?,?,?,?,?)",
                (str(source), stat.st_dev, stat.st_ino, stat.st_size,
                 stat.st_mtime_ns, stat.st_ctime_ns, digest),
            )
        old_hash = MODULE.content_hash
        MODULE.content_hash = lambda _: (_ for _ in ()).throw(AssertionError("cached media was read"))
        try:
            assert MODULE.verify(source) == digest
        finally:
            MODULE.content_hash = old_hash
            MODULE.ROOT = old_root

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "moved" / "cached.mkv"
        source.parent.mkdir()
        source.write_bytes(b"verified moved media bytes")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        MODULE.ROOT = cache
        stat = source.stat()
        digest = "d" * 64
        receipt = {
            "path": str(root / "old" / "cached.mkv"),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "sha256": digest,
            "decode_exit": 0,
            "probe": {
                "format": {"duration": "1542.124000"},
                "streams": [
                    {"index": 0, "codec_type": "video"},
                    {"index": 1, "codec_type": "subtitle", "tags": {"language": "eng"}},
                    {"index": 2, "codec_type": "audio", "codec_name": "opus",
                     "tags": {"LANGUAGE": "jpn"}, "disposition": {"default": 1}},
                    {"index": 3, "codec_type": "audio", "tags": {"language": "eng"}},
                ]
            },
        }
        db = cache / "receipts.sqlite"
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE receipts(hash TEXT PRIMARY KEY,size INTEGER,result TEXT)")
            connection.execute(
                "INSERT INTO receipts VALUES (?,?,?)", (digest, stat.st_size, json.dumps(receipt))
            )
            connection.execute(
                """CREATE TABLE file_receipt_identities (
                    path TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY(path, device, inode, size, mtime_ns, ctime_ns)
                )"""
            )
            connection.execute(
                "INSERT INTO file_receipt_identities VALUES (?,?,?,?,?,?,?)",
                (str(source), stat.st_dev, stat.st_ino, stat.st_size,
                 stat.st_mtime_ns, stat.st_ctime_ns, digest),
            )
        old_hash = MODULE.content_hash
        MODULE.content_hash = lambda _: (_ for _ in ()).throw(AssertionError("moved media was read"))
        try:
            inspected = MODULE.inspect_cached_receipt(source)
            assert inspected["full_decode"] == "pass"
            assert inspected["english_subtitle_streams"][0]["index"] == 1
            assert inspected["duration"] == "1542.124000"
            assert [s["language"] for s in inspected["audio_streams"]] == ["jpn", "eng"]
            assert inspected["audio_streams"][0]["default"]
        finally:
            MODULE.content_hash = old_hash
            MODULE.ROOT = old_root

        # A different path with the same bytes needs a hash, not a decoder.
        moved = root / "renamed.mkv"
        source.rename(moved)
        digest = MODULE.content_hash(moved)
        receipt["sha256"] = digest
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO receipts VALUES (?,?,?)", (digest, stat.st_size, json.dumps(receipt))
            )
        old_slot = MODULE.device_decode_slot
        MODULE.ROOT = cache
        def forbidden_slot(device):
            raise AssertionError("content receipt waited for a busy volume")
        MODULE.device_decode_slot = forbidden_slot
        try:
            assert MODULE.verify(moved) == digest
            MODULE.content_hash = lambda _: (_ for _ in ()).throw(AssertionError("rehash"))
            assert MODULE.verify(moved) == digest
        finally:
            MODULE.content_hash = old_hash
            MODULE.device_decode_slot = old_slot
            MODULE.ROOT = old_root

    with tempfile.TemporaryDirectory() as temp:
        database = Path(temp) / "receipts.sqlite"
        message = b"decode failed: damaged packet at frame 27\n"
        digest = "e" * 64
        with sqlite3.connect(database) as connection:
            MODULE.ensure_receipt_schema(connection)
            MODULE.store_decode_diagnostic(connection, digest, "final", 1, message)
            row = connection.execute(
                "SELECT content_zlib,uncompressed_bytes,sha256 FROM decode_diagnostics WHERE hash=? AND stage=?",
                (digest, "final"),
            ).fetchone()
        assert row is not None
        assert row[0] != message
        assert zlib.decompress(row[0]) == message
        assert row[1] == len(message)
        assert row[2] == MODULE.hashlib.sha256(message).hexdigest()

    with tempfile.TemporaryDirectory() as temp:
        database = Path(temp) / "legacy-receipts.sqlite"
        with sqlite3.connect(database) as connection:
            connection.execute("""CREATE TABLE decode_diagnostics (
                hash TEXT NOT NULL, stage TEXT NOT NULL, exit_code INTEGER NOT NULL,
                content_zlib BLOB NOT NULL, uncompressed_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY(hash, stage))""")
            MODULE.ensure_receipt_schema(connection)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(decode_diagnostics)")}
        assert "profile" in columns, columns

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "failed.mkv"
        source.write_bytes(b"exact media bytes")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        MODULE.ROOT = cache
        message = b"[matroska,webm @ 0x1] damaged packet at frame 27\n"
        digest = MODULE.content_hash(source)
        with sqlite3.connect(cache / "receipts.sqlite") as connection:
            MODULE.ensure_receipt_schema(connection)
            MODULE.store_decode_diagnostic(connection, digest, "initial", 1, message)
        try:
            inspected = MODULE.inspect_decode_diagnostic(source)
            assert inspected["sha256"] == digest
            assert inspected["size"] == source.stat().st_size
            assert inspected["diagnostics"] == [{
                "stage": "initial",
                "exit_code": 1,
                "created": inspected["diagnostics"][0]["created"],
                "uncompressed_bytes": len(message),
                "stderr_preview": message.decode(),
                "truncated": False,
            }]
            with sqlite3.connect(cache / "receipts.sqlite") as connection:
                MODULE.remember_file_identity(connection, source, source.stat(), digest)
            with patch.object(MODULE, "content_hash", wraps=MODULE.content_hash) as hash_file:
                assert MODULE.inspect_decode_diagnostic(source) == inspected
                hash_file.assert_not_called()
                source.write_bytes(b"other media bytes")
                os.utime(source, (1000, 1000))
                try:
                    MODULE.inspect_decode_diagnostic(source)
                except ValueError as exc:
                    assert "no failed full-decode diagnostic" in str(exc)
                else:
                    raise AssertionError("stale failure reused")
                hash_file.assert_called_once_with(source)
        finally:
            MODULE.ROOT = old_root

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "changed.mkv"
        source.write_bytes(b"old media bytes")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        MODULE.ROOT = cache
        stat = source.stat()
        db = cache / "receipts.sqlite"
        with sqlite3.connect(db) as connection:
            connection.execute(
                """CREATE TABLE file_receipt_identities (
                    path TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY(path, device, inode, size, mtime_ns, ctime_ns)
                )"""
            )
            connection.execute(
                "INSERT INTO file_receipt_identities VALUES (?,?,?,?,?,?,?)",
                (str(source), stat.st_dev, stat.st_ino, stat.st_size,
                 stat.st_mtime_ns, stat.st_ctime_ns, "b" * 64),
            )
        source.write_bytes(b"new media bytes with changed identity")
        calls: list[Path] = []
        old_hash = MODULE.content_hash
        old_locked = MODULE._verify_locked
        MODULE.content_hash = lambda path: calls.append(Path(path)) or "c" * 64
        MODULE._verify_locked = lambda path, before, digest, *_args: digest
        try:
            assert MODULE.verify(source) == "c" * 64
            assert calls == [source]
        finally:
            MODULE.content_hash = old_hash
            MODULE._verify_locked = old_locked
            MODULE.ROOT = old_root

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "failed.mkv"
        source.write_bytes(b"corrupt media bytes")
        renamed = root / "renamed-failed.mkv"
        renamed.write_bytes(source.read_bytes())
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_profile = getattr(MODULE, "decode_profile", None)
        old_run = MODULE.subprocess.run
        old_ffmpeg = MODULE.run_ffmpeg_with_progress
        MODULE.ROOT = cache
        MODULE.decode_profile = lambda: "test-profile-v1"
        calls = {"ffmpeg": 0}

        def fake_probe(command, **_kwargs):
            assert command[0] == "ffprobe"
            return type("ProbeResult", (), {
                "stdout": json.dumps({
                    "streams": [{"codec_type": "video", "codec_name": "h264", "index": 0}],
                    "format": {"format_name": "matroska,webm", "duration": "1"},
                })
            })()

        def fake_failed_decode(command, *_args, **_kwargs):
            calls["ffmpeg"] += 1
            return MODULE.subprocess.CompletedProcess(command, 1, b"", b"corrupt frame")

        def expect_decode_failure(path):
            try:
                MODULE.verify(path)
            except AssertionError:
                return
            raise AssertionError("corrupt media unexpectedly passed full decode")

        MODULE.subprocess.run = fake_probe
        MODULE.run_ffmpeg_with_progress = fake_failed_decode
        try:
            expect_decode_failure(source)
            expect_decode_failure(source)
            assert calls["ffmpeg"] == 1, calls
            expect_decode_failure(renamed)
            assert calls["ffmpeg"] == 1, calls

            source.write_bytes(b"changed corrupt media bytes")
            expect_decode_failure(source)
            assert calls["ffmpeg"] == 2, calls

            MODULE.decode_profile = lambda: "test-profile-v2"
            expect_decode_failure(source)
            assert calls["ffmpeg"] == 3, calls
        finally:
            MODULE.ROOT = old_root
            MODULE.subprocess.run = old_run
            MODULE.run_ffmpeg_with_progress = old_ffmpeg
            if old_profile is None:
                del MODULE.decode_profile
            else:
                MODULE.decode_profile = old_profile

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "legacy-failed.mkv"
        source.write_bytes(b"legacy corrupt media bytes")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_profile = getattr(MODULE, "decode_profile", None)
        old_run = MODULE.subprocess.run
        old_ffmpeg = MODULE.run_ffmpeg_with_progress
        MODULE.ROOT = cache
        MODULE.decode_profile = lambda: "test-profile-v2"
        calls = {"ffmpeg": 0}
        digest = MODULE.content_hash(source)
        with sqlite3.connect(cache / "receipts.sqlite") as connection:
            MODULE.ensure_receipt_schema(connection)
            MODULE.store_decode_diagnostic(
                connection,
                digest,
                "initial",
                1,
                b"corrupt decoded frame",
            )

        def fake_probe(command, **_kwargs):
            return type("ProbeResult", (), {
                "stdout": json.dumps({
                    "streams": [{"codec_type": "video", "codec_name": "h264", "index": 0}],
                    "format": {"format_name": "matroska,webm", "duration": "1"},
                })
            })()

        def fake_decode(command, *_args, **_kwargs):
            calls["ffmpeg"] += 1
            return MODULE.subprocess.CompletedProcess(command, 1, b"", b"corrupt decoded frame")

        MODULE.subprocess.run = fake_probe
        MODULE.run_ffmpeg_with_progress = fake_decode
        try:
            try:
                MODULE.verify(source)
            except AssertionError:
                pass
            else:
                raise AssertionError("legacy failed decode unexpectedly passed")
            assert calls["ffmpeg"] == 0, calls

            source.write_bytes(b"legacy temporarily unreadable media bytes")
            transient_digest = MODULE.content_hash(source)
            with sqlite3.connect(cache / "receipts.sqlite") as connection:
                MODULE.store_decode_diagnostic(
                    connection,
                    transient_digest,
                    "initial",
                    1,
                    b"Input/output error",
                )
            try:
                MODULE.verify(source)
            except AssertionError:
                pass
            else:
                raise AssertionError("transient legacy failure unexpectedly passed")
            assert calls["ffmpeg"] == 1, calls
        finally:
            MODULE.ROOT = old_root
            MODULE.subprocess.run = old_run
            MODULE.run_ffmpeg_with_progress = old_ffmpeg
            if old_profile is None:
                del MODULE.decode_profile
            else:
                MODULE.decode_profile = old_profile

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "transient.mkv"
        source.write_bytes(b"temporarily unreadable media")
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_profile = getattr(MODULE, "decode_profile", None)
        old_run = MODULE.subprocess.run
        old_ffmpeg = MODULE.run_ffmpeg_with_progress
        MODULE.ROOT = cache
        MODULE.decode_profile = lambda: "test-profile-v1"
        calls = {"ffmpeg": 0}

        def fake_probe(command, **_kwargs):
            return type("ProbeResult", (), {
                "stdout": json.dumps({
                    "streams": [{"codec_type": "video", "codec_name": "h264", "index": 0}],
                    "format": {"format_name": "matroska,webm", "duration": "1"},
                })
            })()

        def fake_transient_failure(command, *_args, **_kwargs):
            calls["ffmpeg"] += 1
            return MODULE.subprocess.CompletedProcess(command, 1, b"", b"Input/output error")

        def expect_decode_failure():
            try:
                MODULE.verify(source)
            except AssertionError:
                return
            raise AssertionError("unreadable media unexpectedly passed full decode")

        MODULE.subprocess.run = fake_probe
        MODULE.run_ffmpeg_with_progress = fake_transient_failure
        try:
            expect_decode_failure()
            expect_decode_failure()
            assert calls["ffmpeg"] == 2, calls
        finally:
            MODULE.ROOT = old_root
            MODULE.subprocess.run = old_run
            MODULE.run_ffmpeg_with_progress = old_ffmpeg
            if old_profile is None:
                del MODULE.decode_profile
            else:
                MODULE.decode_profile = old_profile

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        historical = root / "old" / "episode.mkv"
        historical.parent.mkdir()
        historical.write_bytes(b"same inode after rename")
        current = root / "new" / historical.name
        current.parent.mkdir()
        cache = root / "cache"
        cache.mkdir()
        old_root = MODULE.ROOT
        old_profile = getattr(MODULE, "decode_profile", None)
        old_hash = MODULE.content_hash
        MODULE.ROOT = cache
        MODULE.decode_profile = lambda: "test-profile-v1"
        stat = historical.stat()
        digest = MODULE.content_hash(historical)
        receipt = {
            "path": str(historical),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "sha256": digest,
            "decode_profile": "test-profile-v1",
            "checked": 123.0,
            "decode_exit": 0,
            "probe": {"streams": [{"codec_type": "video"}]},
        }
        with sqlite3.connect(cache / "receipts.sqlite") as connection:
            MODULE.ensure_receipt_schema(connection)
            connection.execute(
                "INSERT INTO receipts VALUES (?,?,?)",
                (digest, stat.st_size, json.dumps(receipt)),
            )
            MODULE.remember_file_identity(connection, historical, stat, digest)
        historical.rename(current)
        MODULE.content_hash = lambda _: (_ for _ in ()).throw(
            AssertionError("history inspection must not hash or decode media")
        )
        try:
            history = MODULE.inspect_receipt_history(current)
            assert history["path"] == str(current)
            assert history["counts"]["receipts"] == 1
            assert "same_inode" in history["matches"][0]["matched_by"]
            assert history["matches"][0]["receipt_status"] == "hash_required_after_rename"
            assert history["matches"][0]["checked"] == 123.0
            hash_calls = []
            MODULE.content_hash = lambda media: hash_calls.append(Path(media)) or digest
            content_match = MODULE.inspect_content_receipt(current)
            assert content_match["receipt_status"] == "reusable_by_content_hash"
            assert content_match["sha256"] == digest
            assert content_match["duration"] is None
            assert content_match["audio_streams"] == []
            assert hash_calls == [current]
            ffmpeg_calls = []
            old_run = MODULE.subprocess.run
            old_ffmpeg = MODULE.run_ffmpeg_with_progress
            MODULE.subprocess.run = lambda *args, **_kwargs: ffmpeg_calls.append(args)
            MODULE.run_ffmpeg_with_progress = lambda *args, **_kwargs: ffmpeg_calls.append(args)
            try:
                MODULE.content_hash = lambda _: "b" * 64
                try:
                    MODULE.verify(current, cache_only=True)
                except ValueError as exc:
                    assert "No matching full-decode receipt" in str(exc)
                else:
                    raise AssertionError("same size without a receipt must not pass")
                assert not MODULE.cached_digest_for_identity(current, current.stat(), "test-profile-v1")
                MODULE.content_hash = lambda media: hash_calls.append(Path(media)) or digest
                assert MODULE.verify(current, cache_only=True) == digest
                assert MODULE.verify(current) == digest
                assert hash_calls == [current, current]
                assert ffmpeg_calls == []
                with sqlite3.connect(cache / "receipts.sqlite") as connection:
                    assert connection.execute(
                        "SELECT COUNT(*) FROM file_receipt_identities WHERE path=?", (str(current),)
                    ).fetchone()[0] == 1
            finally:
                MODULE.subprocess.run = old_run
                MODULE.run_ffmpeg_with_progress = old_ffmpeg
        finally:
            MODULE.ROOT = old_root
            MODULE.content_hash = old_hash
            if old_profile is None:
                del MODULE.decode_profile
            else:
                MODULE.decode_profile = old_profile


if __name__ == "__main__":
    main()

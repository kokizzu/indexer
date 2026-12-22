#!/usr/bin/env python3
"""Focused tests for live full-decode progress reporting."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import zlib

import media_mount_guard


SCRIPT = Path(__file__).with_name("media_integrity_gate.py")
SPEC = importlib.util.spec_from_file_location("media_integrity_gate_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def main() -> None:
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
        MODULE.verify = lambda path: "a" * 64
        media_mount_guard.preflight = lambda *_args, **_kwargs: []
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                result = MODULE.main([str(SCRIPT), "verify", str(source)])
        finally:
            MODULE.verify = original_verify
            media_mount_guard.preflight = original_preflight
        assert result == 0
        assert "FULL DECODE VERIFIED" in output.getvalue()
        assert str(source) in output.getvalue()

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
                "streams": [
                    {"index": 0, "codec_type": "video"},
                    {"index": 1, "codec_type": "subtitle", "tags": {"language": "eng"}},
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
        finally:
            MODULE.content_hash = old_hash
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
        MODULE._verify_locked = lambda path, before, digest: digest
        try:
            assert MODULE.verify(source) == "c" * 64
            assert calls == [source]
        finally:
            MODULE.content_hash = old_hash
            MODULE._verify_locked = old_locked
            MODULE.ROOT = old_root


if __name__ == "__main__":
    main()

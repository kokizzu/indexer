#!/usr/bin/env python3
"""Verify the installed root helper reads a protected fixture and streams to a user-owned file."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


EXPECTED_BINARY = Path("/usr/local/lib/indexer/indexer-backup-helper")
WRITER_CODE = """import os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'wb') as target:
    while True:
        chunk = sys.stdin.buffer.read(1024 * 1024)
        if not chunk:
            break
        target.write(chunk)
"""
READ_DENIAL_CODE = """import sys
try:
    open(sys.argv[1], 'rb').close()
except PermissionError:
    raise SystemExit(0)
raise SystemExit(1)
"""


def fail(message: str, stderr: str = "") -> None:
    if stderr:
        message = f"{message}: {stderr.strip()}"
    raise SystemExit(message)


def helper_command(binary: Path, source: Path, *args: str) -> list[str]:
    return [
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        "PASSWORD=isolated-fixture-only",
        f"BACKUP_SOURCES={source}",
        "EXCLUDE_SOURCES=",
        str(binary),
        "backup-helper",
        *args,
    ]


def main() -> None:
    if os.geteuid() != 0:
        fail("run through make backup-helper-install-verify or backup-helper-fixture-test")
    if len(sys.argv) != 2:
        fail("usage: backup_helper_fixture.py <backup-user>")
    try:
        destination_user = pwd.getpwnam(sys.argv[1])
    except KeyError:
        fail("backup destination user is unavailable")
    if destination_user.pw_uid == 0:
        fail("backup destination user must be non-root")

    binary = EXPECTED_BINARY
    try:
        binary_info = binary.stat()
    except OSError:
        fail("installed backup helper is unavailable")
    if binary_info.st_uid != 0 or binary_info.st_mode & 0o022:
        fail("installed backup helper is not protected as a root-owned file")
    if shutil.which("zstd") is None or shutil.which("runuser") is None:
        fail("zstd and runuser are required for the isolated fixture")

    payload = b"root-readable source fixture; user-owned archive destination\n"
    with tempfile.TemporaryDirectory(prefix="indexer-backup-helper-fixture-") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        project = root / "project"
        source = root / "protected-source"
        destination = root / "user-destination"
        project.mkdir(mode=0o755)
        source.mkdir(mode=0o700)
        destination.mkdir(mode=0o700)
        os.chown(source, 0, 0)
        os.chown(destination, destination_user.pw_uid, destination_user.pw_gid)
        protected = source / "fixture.txt"
        protected.write_bytes(payload)
        protected.chmod(0)
        os.chown(protected, 0, 0)
        database = source / "live.sqlite"
        live = sqlite3.connect(database)
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE sample(value INTEGER)")
        live.execute("INSERT INTO sample VALUES (42)")
        live.commit()
        live.execute("INSERT INTO sample VALUES (99)")
        (project / "backup-sqlite.local.json").write_text(json.dumps([str(database)]))

        denied = subprocess.run(
            ["runuser", "-u", destination_user.pw_name, "--", "python3", "-c", READ_DENIAL_CODE, str(protected)],
            check=False,
            capture_output=True,
            text=True,
        )
        if denied.returncode != 0:
            fail("the fixture source was unexpectedly readable by the destination user", denied.stderr)

        manifest_result = subprocess.run(
            helper_command(binary, source, "backup/archive-sources"),
            cwd=project,
            check=False,
            capture_output=True,
            text=True,
        )
        if manifest_result.returncode != 0:
            fail("root helper could not enumerate the protected fixture", manifest_result.stderr)
        try:
            manifest = json.loads(manifest_result.stdout)
            sources = manifest["sources"]
            if len(sources) != 1 or len(sources[0]["id"]) != 24:
                raise ValueError("unexpected source manifest")
            source_id = sources[0]["id"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            fail("root helper returned an invalid fixture manifest")

        archive = destination / "fixture.tar.zst"
        writer = subprocess.Popen(
            ["runuser", "-u", destination_user.pw_name, "--", "python3", "-c", WRITER_CODE, str(archive)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=False,
        )
        if writer.stdin is None:
            writer.kill()
            fail("user-side fixture writer could not start")
        helper = subprocess.Popen(
            helper_command(
                binary,
                source,
                "backup/archive-stream",
                json.dumps({"sourceId": source_id}, separators=(",", ":")),
            ),
            cwd=project,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if helper.stdout is None:
            helper.kill()
            writer.kill()
            fail("root helper did not provide an archive stream")
        while True:
            chunk = helper.stdout.read(1024 * 1024)
            if not chunk:
                break
            writer.stdin.write(chunk)
        helper.stdout.close()
        writer.stdin.close()
        helper_rc = helper.wait()
        live.close()
        writer_error = writer.stderr.read().decode("utf-8", errors="replace") if writer.stderr else ""
        writer_rc = writer.wait()
        if helper_rc != 0:
            fail("root helper could not stream the protected fixture")
        if writer_rc != 0:
            fail("unprivileged destination writer failed", writer_error)

        info = archive.stat()
        if info.st_uid != destination_user.pw_uid or info.st_mode & 0o777 != 0o600:
            fail("archive destination is not owned by the backup user with mode 0600")
        if info.st_size == 0:
            fail("root helper returned an empty fixture archive")

        decoder = subprocess.Popen(
            ["zstd", "-q", "-dc", str(archive)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if decoder.stdout is None:
            decoder.kill()
            fail("zstd could not decode the fixture archive")
        found = False
        restored = project / "restored.sqlite"
        with tarfile.open(fileobj=decoder.stdout, mode="r|") as tar:
            for member in tar:
                if "/protected-source/live.sqlite-" in member.name:
                    fail("unexpected SQLite sidecar in fixture archive")
                if member.name.endswith("/protected-source/live.sqlite"):
                    restored.write_bytes(tar.extractfile(member).read())
                if member.name.endswith("/protected-source/fixture.txt"):
                    extracted = tar.extractfile(member)
                    if extracted is None or extracted.read() != payload:
                        decoder.kill()
                        fail("fixture archive does not contain the protected source bytes")
                    found = True
        decoder.stdout.close()
        if decoder.wait() != 0 or not found:
            fail("user-owned fixture archive verification failed")
        if not restored.is_file():
            fail("missing SQLite snapshot")
        check = sqlite3.connect(restored)
        try:
            if check.execute("SELECT value FROM sample").fetchall() != [(42,)]:
                fail("SQLite fixture did not recover exactly the committed row")
        finally:
            check.close()
        print("restored committed SQLite WAL data without sidecars")

    print("root read a mode-000 source; the backup user wrote and verified the archive")


if __name__ == "__main__":
    main()

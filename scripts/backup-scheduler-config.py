#!/usr/bin/env python3
"""Update the local backup scheduler flag without displaying other config."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile


KEY = b"BACKUP_SCHEDULER_ENABLED"
LOCAL_OVERRIDE = Path(".env.override")


def disable_local_scheduler(path: Path = LOCAL_OVERRIDE) -> None:
    if path.is_symlink():
        raise RuntimeError(f"local override must not be a symlink: {path}")
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(f"local override must be a regular file: {path}")
        if metadata.st_uid != os.geteuid():
            raise RuntimeError(f"local override must be owned by the current user: {path}")
        content = path.read_bytes()
    except FileNotFoundError:
        metadata = None
        content = b""

    lines = content.splitlines(keepends=True)
    matches = []
    for index, line in enumerate(lines):
        body = line.rstrip(b"\r\n")
        stripped = body.lstrip()
        if stripped.startswith(b"#"):
            continue
        key, separator, _ = stripped.partition(b"=")
        if separator and key.strip() == KEY:
            matches.append(index)
    if len(matches) > 1:
        raise RuntimeError("local override has duplicate BACKUP_SCHEDULER_ENABLED entries")

    replacement = KEY + b"=false"
    if matches:
        index = matches[0]
        original = lines[index]
        ending = b"\r\n" if original.endswith(b"\r\n") else b"\n" if original.endswith(b"\n") else b""
        body = original.rstrip(b"\r\n")
        _, _, comment = body.partition(b"#")
        if comment:
            replacement += b" #" + comment
        lines[index] = replacement + ending
    else:
        if content and not content.endswith((b"\n", b"\r")):
            lines.append(b"\n")
        lines.append(replacement + b"\n")

    updated = b"".join(lines)
    fd, temporary = tempfile.mkstemp(prefix=".env.override.indexer-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        if metadata is not None:
            os.fchown(fd, metadata.st_uid, metadata.st_gid)
        with os.fdopen(fd, "wb") as output:
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise

    print(f"Set BACKUP_SCHEDULER_ENABLED=false in {path}; mode 0600.")


def plan_local_scheduler_disable(path: Path = LOCAL_OVERRIDE) -> None:
    if path.is_symlink():
        raise RuntimeError(f"local override must not be a symlink: {path}")
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(f"local override must be a regular file: {path}")
        if metadata.st_uid != os.geteuid():
            raise RuntimeError(f"local override must be owned by the current user: {path}")
        content = path.read_bytes()
        mode = stat.S_IMODE(metadata.st_mode)
    except FileNotFoundError:
        content = b""
        mode = None
    entries = 0
    for line in content.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(b"#"):
            continue
        key, separator, _ = stripped.partition(b"=")
        if separator and key.strip() == KEY:
            entries += 1
    if entries > 1:
        raise RuntimeError("local override has duplicate BACKUP_SCHEDULER_ENABLED entries")
    current = f"mode {mode:04o}" if mode is not None else "file absent"
    print(
        f"Plan: set BACKUP_SCHEDULER_ENABLED=false in {path}; preserve other contents; "
        f"set mode 0600 (currently {current})."
    )


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: backup-scheduler-config.py plan|disable")
    if sys.argv[1] == "plan":
        plan_local_scheduler_disable()
    elif sys.argv[1] == "disable":
        disable_local_scheduler()
    else:
        raise SystemExit("unknown mode")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error

#!/usr/bin/env python3
"""Remove only an unchanged, explicitly reviewed private scratch directory."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any


class CleanupError(RuntimeError):
    pass


def secure_private_directory(raw_path: str) -> dict[str, Any]:
    root = Path(raw_path)
    if not root.is_absolute() or root.parent != Path("/tmp") or not root.name.startswith("indexer-"):
        raise CleanupError("scratch must be one exact direct child of /tmp named indexer-*")
    try:
        before = root.lstat()
    except OSError as exc:
        raise CleanupError(f"cannot inspect scratch directory: {exc}") from exc
    if not stat.S_ISDIR(before.st_mode) or root.is_symlink():
        raise CleanupError("scratch path is not a real directory")
    if before.st_uid != os.getuid():
        raise CleanupError("scratch directory is not owned by this user")
    if root.resolve(strict=True) != root:
        raise CleanupError("scratch path is not canonical")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(root, flags)
    except OSError as exc:
        raise CleanupError(f"cannot open scratch directory: {exc}") from exc
    try:
        opened = os.fstat(root_fd)
        if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise CleanupError("scratch directory changed while opening")
        os.fchmod(root_fd, 0o700)
        secured = os.fstat(root_fd)
        if secured.st_uid != os.getuid() or secured.st_mode & 0o077:
            raise CleanupError("could not make scratch directory private")
        return {"directory": str(root), "mode": oct(stat.S_IMODE(secured.st_mode)), "secured": True}
    finally:
        os.close(root_fd)


def checked_root(raw_path: str) -> Path:
    root = Path(raw_path)
    if not root.is_absolute() or root.parent != Path("/tmp") or not root.name.startswith("indexer-"):
        raise CleanupError("scratch must be one exact direct child of /tmp named indexer-*")
    try:
        info = root.lstat()
    except OSError as exc:
        raise CleanupError(f"cannot inspect scratch directory: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or root.is_symlink():
        raise CleanupError("scratch path is not a real directory")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CleanupError("scratch directory must be owned by this user and private (0700 or stricter)")
    if root.resolve(strict=True) != root:
        raise CleanupError("scratch path is not canonical")
    return root


def _same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino, left.st_size, left.st_mtime_ns) == (
        right.st_dev,
        right.st_ino,
        right.st_size,
        right.st_mtime_ns,
    )


def _snapshot_file(root_fd: int, root: Path, name: str) -> dict[str, Any]:
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        raise CleanupError(f"refusing hidden or non-leaf scratch entry: {name!r}")
    try:
        before = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except OSError as exc:
        raise CleanupError(f"cannot inspect {root / name}: {exc}") from exc
    if not stat.S_ISREG(before.st_mode):
        raise CleanupError(f"scratch entry is not a regular file: {root / name}")
    if before.st_uid != os.getuid():
        raise CleanupError(f"scratch entry is not owned by this user: {root / name}")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(name, flags, dir_fd=root_fd)
    except OSError as exc:
        raise CleanupError(f"cannot open reviewed scratch file {root / name}: {exc}") from exc
    digest = hashlib.sha256()
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or not _same_identity(before, opened):
            raise CleanupError(f"scratch entry changed while opening: {root / name}")
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not _same_identity(opened, after) or not _same_identity(after, current):
            raise CleanupError(f"scratch entry changed while hashing: {root / name}")
    finally:
        os.close(fd)
    return {
        "path": str(root / name),
        "device": before.st_dev,
        "inode": before.st_ino,
        "size": before.st_size,
        "mtime_ns": before.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }


def snapshot(raw_path: str) -> tuple[Path, dict[str, Any]]:
    root = checked_root(raw_path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    root_fd = os.open(root, flags)
    try:
        names = sorted(os.listdir(root_fd))
        if not names:
            raise CleanupError("scratch directory is empty")
        files = [_snapshot_file(root_fd, root, name) for name in names]
        root_info = os.fstat(root_fd)
        payload = {
            "directory": str(root),
            "directory_device": root_info.st_dev,
            "directory_inode": root_info.st_ino,
            "files": files,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        plan = {
            **payload,
            "manifest_sha256": hashlib.sha256(encoded).hexdigest(),
            "file_count": len(files),
            "total_bytes": sum(item["size"] for item in files),
        }
        return root, plan
    finally:
        os.close(root_fd)


def snapshot_file(raw_path: str) -> tuple[Path, dict[str, Any]]:
    path = Path(raw_path)
    if not path.is_absolute() or path.parent != Path("/tmp") or not path.name.startswith("indexer-"):
        raise CleanupError("scratch file must be one exact direct child of /tmp named indexer-*")
    try:
        before = path.lstat()
    except OSError as exc:
        raise CleanupError(f"cannot inspect scratch file: {exc}") from exc
    if not stat.S_ISREG(before.st_mode) or path.is_symlink():
        raise CleanupError("scratch path is not a regular file")
    if before.st_uid != os.getuid() or before.st_mode & 0o077:
        raise CleanupError("scratch file must be owned by this user and private (0600 or stricter)")
    if path.resolve(strict=True) != path:
        raise CleanupError("scratch file path is not canonical")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CleanupError(f"cannot open scratch file: {exc}") from exc
    digest = hashlib.sha256()
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or not _same_identity(before, opened):
            raise CleanupError("scratch file changed while opening")
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
        after = os.fstat(fd)
        current = path.lstat()
        if not _same_identity(opened, after) or not _same_identity(after, current):
            raise CleanupError("scratch file changed while hashing")
    finally:
        os.close(fd)

    payload = {
        "path": str(path),
        "device": before.st_dev,
        "inode": before.st_ino,
        "size": before.st_size,
        "mtime_ns": before.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return path, {
        **payload,
        "manifest_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def apply(raw_path: str, expected_digest: str) -> dict[str, Any]:
    if len(expected_digest) != 64 or any(char not in "0123456789abcdef" for char in expected_digest):
        raise CleanupError("apply requires the exact lowercase 64-character plan digest")
    root, plan = snapshot(raw_path)
    if plan["manifest_sha256"] != expected_digest:
        raise CleanupError("scratch contents changed after review; no files removed")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    root_fd = os.open(root, flags)
    try:
        current_names = sorted(os.listdir(root_fd))
        expected_names = [Path(item["path"]).name for item in plan["files"]]
        if current_names != expected_names:
            raise CleanupError("scratch contents changed after review; no files removed")
        for item in plan["files"]:
            current = _snapshot_file(root_fd, root, Path(item["path"]).name)
            if current != item:
                raise CleanupError(f"scratch file changed after review: {item['path']}")
        for item in plan["files"]:
            os.unlink(Path(item["path"]).name, dir_fd=root_fd)
    finally:
        os.close(root_fd)
    root.rmdir()
    return {
        "directory": str(root),
        "manifest_sha256": expected_digest,
        "removed_files": plan["file_count"],
        "removed_bytes": plan["total_bytes"],
    }


def apply_file(raw_path: str, expected_digest: str) -> dict[str, Any]:
    if len(expected_digest) != 64 or any(char not in "0123456789abcdef" for char in expected_digest):
        raise CleanupError("apply-file requires the exact lowercase 64-character plan digest")
    path, plan = snapshot_file(raw_path)
    if plan["manifest_sha256"] != expected_digest:
        raise CleanupError("scratch file changed after review; no file removed")

    parent = Path("/tmp")
    parent_info = parent.lstat()
    if not stat.S_ISDIR(parent_info.st_mode) or parent.is_symlink():
        raise CleanupError("scratch parent is not a real directory")
    parent_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = os.open(parent, parent_flags)
    try:
        opened_parent = os.fstat(parent_fd)
        if (opened_parent.st_dev, opened_parent.st_ino) != (parent_info.st_dev, parent_info.st_ino):
            raise CleanupError("scratch parent changed while opening")
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
        ) != (
            plan["device"],
            plan["inode"],
            plan["size"],
            plan["mtime_ns"],
        ):
            raise CleanupError("scratch file changed after review; no file removed")
        os.unlink(path.name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    return {
        "path": str(path),
        "manifest_sha256": expected_digest,
        "removed_bytes": plan["size"],
    }


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 4):
        print(
            "usage: reviewed_scratch_cleanup.py secure|plan|apply|verify|plan-file|apply-file|verify-file ABSOLUTE_PATH [MANIFEST_SHA256]",
            file=sys.stderr,
        )
        return 2
    mode, directory = argv[1], argv[2]
    digest = argv[3] if len(argv) == 4 else ""
    try:
        if mode == "secure":
            if digest:
                raise CleanupError("secure does not accept a digest")
            print(json.dumps(secure_private_directory(directory), sort_keys=True))
        elif mode == "plan":
            if digest:
                raise CleanupError("plan does not accept a digest")
            root, plan = snapshot(directory)
            print(json.dumps(plan, indent=2, sort_keys=True))
        elif mode == "plan-file":
            if digest:
                raise CleanupError("plan-file does not accept a digest")
            _, plan = snapshot_file(directory)
            print(json.dumps(plan, indent=2, sort_keys=True))
        elif mode == "apply":
            if os.environ.get("SCRATCH_CONSUMERS_CHECKED") != "1":
                raise CleanupError("apply requires SCRATCH_CONSUMERS_CHECKED=1 after an external active-consumer check")
            result = apply(directory, digest)
            print(json.dumps(result, sort_keys=True))
        elif mode == "apply-file":
            if os.environ.get("SCRATCH_CONSUMERS_CHECKED") != "1":
                raise CleanupError("apply-file requires SCRATCH_CONSUMERS_CHECKED=1 after an external active-consumer check")
            result = apply_file(directory, digest)
            print(json.dumps(result, sort_keys=True))
        elif mode == "verify":
            path = Path(directory)
            if os.path.lexists(path):
                raise CleanupError(f"scratch directory still exists: {path}")
            print(json.dumps({"directory": str(path), "manifest_sha256": digest, "verified": True}, sort_keys=True))
        elif mode == "verify-file":
            path = Path(directory)
            if os.path.lexists(path):
                raise CleanupError(f"scratch file still exists: {path}")
            print(json.dumps({"path": str(path), "manifest_sha256": digest, "verified": True}, sort_keys=True))
        else:
            raise CleanupError(f"unknown mode: {mode}")
    except (CleanupError, OSError) as exc:
        print(f"error\t{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

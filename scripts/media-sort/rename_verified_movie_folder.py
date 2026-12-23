#!/usr/bin/env python3
"""Remove a resolved =raw marker from one detached movie folder."""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import sort_finished_qbt_current as sorter


VIDEO_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".mpg", ".mpeg"}
ENGLISH_WORDS = {
    "a", "about", "after", "again", "all", "am", "an", "and", "any", "are", "as",
    "at", "be", "been", "before", "but", "by", "can", "could", "did", "do", "does",
    "for", "from", "get", "got", "had", "has", "have", "he", "her", "here", "him",
    "his", "how", "i", "if", "in", "into", "is", "it", "just", "know", "like", "me",
    "my", "no", "not", "now", "of", "on", "one", "or", "our", "out", "said", "see",
    "she", "so", "some", "that", "the", "their", "them", "there", "they", "this", "to",
    "up", "us", "was", "we", "were", "what", "when", "where", "which", "who", "will",
    "with", "would", "you", "your",
}


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _overlapping_owners(target: Path, qbt_paths: Iterable[Path]) -> list[str]:
    resolved = target.resolve(strict=False)
    return sorted(
        str(owner)
        for owner in qbt_paths
        if _is_within(resolved, owner) or _is_within(owner, resolved)
    )


def _require_detached(target: Path, qbt_paths: Iterable[Path]) -> None:
    owners = _overlapping_owners(target, qbt_paths)
    if owners:
        raise ValueError(f"qB-managed path overlap: {owners}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_inventory(root: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in list(directories):
            path = current_path / name
            if path.is_symlink():
                raise ValueError(f"symlink directory is not allowed: {path}")
            entries.append(_entry(path, root, is_file=False))
        for name in files:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"non-regular file is not allowed: {path}")
            entries.append(_entry(path, root, is_file=True))
    entries.sort(key=lambda item: (item["path"], item["kind"]))
    return entries


def _entry(path: Path, root: Path, *, is_file: bool) -> dict[str, Any]:
    info = path.stat(follow_symlinks=False)
    if is_file and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"non-regular file is not allowed: {path}")
    if not is_file and not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"non-directory entry is not allowed: {path}")
    item: dict[str, Any] = {
        "path": path.relative_to(root).as_posix(),
        "kind": "file" if is_file else "directory",
        "device": info.st_dev,
        "inode": info.st_ino,
        "mtime_ns": info.st_mtime_ns,
    }
    if is_file:
        item["size"] = info.st_size
        item["sha256"] = _sha256(path)
    return item


def verify_english_srt_text(text: str) -> bool:
    if not re.search(
        r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}[,.]\d{3}",
        text,
    ):
        return False
    words = re.findall(r"[a-z]+", text.lower())
    common = [word for word in words if word in ENGLISH_WORDS]
    return len(common) >= 5 and len(set(common)) >= 4


def verify_english_srt(path: Path) -> bool:
    if path.suffix.lower() != ".srt" or not path.is_file() or path.is_symlink():
        return False
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    return verify_english_srt_text(text)


def make_plan(source: Path, subtitle: Path, qbt_paths: Iterable[Path]) -> dict[str, Any]:
    source = source.expanduser().absolute()
    subtitle = subtitle.expanduser().absolute()
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"source must be an existing, non-symlink directory: {source}")
    if not source.name.endswith("=raw"):
        raise ValueError("source folder must end with the exact =raw suffix")
    destination = source.with_name(source.name[:-4])
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"destination already exists: {destination}")
    _require_detached(source, qbt_paths)
    if not _is_within(subtitle, source) or not verify_english_srt(subtitle):
        raise ValueError("an English SRT inside the source folder is required")
    entries = _tree_inventory(source)
    videos = [
        item for item in entries
        if item["kind"] == "file" and Path(item["path"]).suffix.lower() in VIDEO_SUFFIXES
    ]
    if not videos:
        raise ValueError("source folder contains no video file")
    relative_subtitle = subtitle.relative_to(source).as_posix()
    if not any(item["path"] == relative_subtitle for item in entries):
        raise ValueError("subtitle is not part of the inventoried source tree")
    return {
        "version": 1,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source": str(source),
        "destination": str(destination),
        "subtitle": relative_subtitle,
        "entries": entries,
    }


def _validate_plan(plan: dict[str, Any]) -> tuple[Path, Path]:
    source = Path(str(plan.get("source", "")))
    destination = Path(str(plan.get("destination", "")))
    if plan.get("version") != 1 or not source.is_absolute() or not destination.is_absolute():
        raise ValueError("unsupported or malformed rename plan")
    if source.parent != destination.parent or not source.name.endswith("=raw"):
        raise ValueError("plan must remove only a terminal =raw suffix from a sibling folder")
    if destination.name != source.name[:-4]:
        raise ValueError("plan destination does not match the exact suffix removal")
    return source, destination


def _assert_snapshot(root: Path, expected: list[dict[str, Any]]) -> None:
    actual = _tree_inventory(root)
    if actual != expected:
        raise ValueError(f"source tree changed since plan: {root}")


def _renameat2_noreplace(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    result = renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _rename_noreplace(source: Path, destination: Path, expected: list[dict[str, Any]]) -> None:
    try:
        _renameat2_noreplace(source, destination)
        return
    except OSError as exc:
        unsupported = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
        if exc.errno not in unsupported:
            raise

    parent_fd = os.open(source.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(errno.EEXIST, "rename destination already exists", str(destination))
        _assert_snapshot(source, expected)
        os.rename(source, destination)
    finally:
        fcntl.flock(parent_fd, fcntl.LOCK_UN)
        os.close(parent_fd)


def apply_plan(plan: dict[str, Any], qbt_paths: Iterable[Path]) -> Path:
    source, destination = _validate_plan(plan)
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"planned source is no longer an existing directory: {source}")
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"destination already exists: {destination}")
    _require_detached(source, qbt_paths)
    _require_detached(destination, qbt_paths)
    _assert_snapshot(source, plan["entries"])
    _rename_noreplace(source, destination, plan["entries"])
    return destination


def verify_plan(plan: dict[str, Any], qbt_paths: Iterable[Path]) -> bool:
    source, destination = _validate_plan(plan)
    if source.exists() or source.is_symlink():
        raise ValueError(f"source still exists after rename: {source}")
    if not destination.is_dir() or destination.is_symlink():
        raise ValueError(f"destination is missing or not a directory: {destination}")
    _require_detached(destination, qbt_paths)
    _assert_snapshot(destination, plan["entries"])
    subtitle = destination / str(plan["subtitle"])
    if not verify_english_srt(subtitle):
        raise ValueError(f"English SRT verification failed after rename: {subtitle}")
    return True


def _write_plan(path: Path, plan: dict[str, Any], *, create: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(plan, stream, ensure_ascii=True, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(temporary, path)
            os.unlink(temporary)
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_plan(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("rename plan must be a JSON object")
    _validate_plan(value)
    return value


def _live_qbt_paths() -> list[Path]:
    return sorter.current_qbt_paths(sorter.QbtClient())


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("source", type=Path)
    plan_parser.add_argument("subtitle", type=Path)
    plan_parser.add_argument("--plan", required=True, type=Path)
    apply_parser = commands.add_parser("apply")
    apply_parser.add_argument("--plan", required=True, type=Path)
    verify_parser = commands.add_parser("verify")
    verify_parser.add_argument("--plan", required=True, type=Path)
    args = parser.parse_args()

    try:
        if args.command == "plan":
            client = sorter.QbtClient()
            paths = [*sorter.qbt_media_paths(client.info()), args.source, args.subtitle]
            sorter.preflight_media_paths(paths, False)
            plan = make_plan(args.source, args.subtitle, sorter.current_qbt_paths(client))
            _write_plan(args.plan, plan, create=True)
            print(f"PLAN READY\t{args.plan}\t{plan['source']} -> {plan['destination']}")
            for entry in plan["entries"]:
                if entry["kind"] == "file":
                    print(f"FILE\t{entry['size']}\t{entry['sha256']}\t{entry['path']}")
            return 0
        plan = _read_plan(args.plan)
        client = sorter.QbtClient()
        planned_paths = sorter.media_paths_in_data(plan)
        sorter.preflight_media_paths([*sorter.qbt_media_paths(client.info()), *planned_paths], args.command == "apply")
        live_qbt_paths = sorter.current_qbt_paths(client)
        if args.command == "apply":
            destination = apply_plan(plan, live_qbt_paths)
            plan["applied_utc"] = datetime.now(timezone.utc).isoformat()
            _write_plan(args.plan, plan, create=False)
            print(f"APPLIED\t{plan['source']} -> {destination}")
            return 0
        verify_plan(plan, live_qbt_paths)
        plan["verified_utc"] = datetime.now(timezone.utc).isoformat()
        _write_plan(args.plan, plan, create=False)
        print(f"VERIFIED\t{plan['destination']}\tfiles={sum(e['kind'] == 'file' for e in plan['entries'])}")
        return 0
    except Exception as exc:
        print(f"ERROR\t{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

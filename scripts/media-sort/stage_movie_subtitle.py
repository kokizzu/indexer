#!/usr/bin/env python3
"""Atomically add one verified English SRT to an exact raw movie folder."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

import rename_verified_movie_folder as movie_raw
import sort_finished_qbt_current as sorter


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"subtitle source is not a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stage_english_srt(source: Path, destination_dir: Path, destination_name: str) -> dict[str, object]:
    source = source.expanduser().absolute()
    destination_dir = destination_dir.expanduser().absolute()
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"subtitle source must be an existing non-symlink file: {source}")
    if destination_dir.is_symlink() or not destination_dir.is_dir():
        raise ValueError(f"destination must be an existing non-symlink directory: {destination_dir}")
    if not destination_dir.name.endswith("=raw"):
        raise ValueError("destination folder must end with the exact =raw suffix")
    if Path(destination_name).name != destination_name or not destination_name.lower().endswith(".srt"):
        raise ValueError("destination name must be a plain .srt basename")
    if not movie_raw.verify_english_srt(source):
        raise ValueError(f"subtitle source is not a valid English SRT: {source}")

    destination = destination_dir / destination_name
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"destination already exists: {destination}")
    sorter.preflight_media_paths([destination_dir], True)
    source_identity = _identity(source)
    source_hash = _sha256(source)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination_name}.", suffix=".tmp", dir=destination_dir,
    )
    temporary = Path(temporary_name)
    try:
        with source.open("rb") as input_stream, os.fdopen(fd, "wb") as output_stream:
            shutil.copyfileobj(input_stream, output_stream, length=1024 * 1024)
            output_stream.flush()
            os.fsync(output_stream.fileno())
        if _identity(source) != source_identity or _sha256(source) != source_hash:
            raise ValueError(f"subtitle source changed during copy: {source}")
        if temporary.stat().st_size != source_identity[2] or _sha256(temporary) != source_hash:
            raise OSError("temporary subtitle copy failed byte-for-byte verification")
        if not movie_raw.verify_english_srt_text(temporary.read_text(encoding="utf-8-sig", errors="replace")):
            raise ValueError("temporary subtitle copy failed English SRT validation")
        os.link(temporary, destination)
        temporary.unlink()
        parent_fd = os.open(destination_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        sorter.preflight_media_paths([destination], True)
        if destination.stat().st_size != source_identity[2] or _sha256(destination) != source_hash:
            raise OSError("installed subtitle failed byte-for-byte verification")
        if not movie_raw.verify_english_srt(destination):
            raise ValueError("installed sidecar failed English SRT validation")
        return {
            "destination": str(destination),
            "size": source_identity[2],
            "sha256": source_hash,
            "english_srt": True,
        }
    finally:
        if temporary.exists():
            temporary.unlink()


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: stage_movie_subtitle.py SOURCE_SRT RAW_MOVIE_FOLDER DESTINATION_BASENAME", file=sys.stderr)
        return 2
    try:
        print(json.dumps(stage_english_srt(Path(argv[1]), Path(argv[2]), argv[3]), indent=2))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

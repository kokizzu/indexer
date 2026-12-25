#!/usr/bin/env python3
"""List video entries in ZIP/RAR media archives without extracting them."""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from media_mount_guard import PinnedPaths, preflight


VIDEO_EXTENSIONS = {
    ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg",
    ".mpg", ".ts", ".vob", ".webm", ".wmv",
}


def list_zip(path: Path, include_all: bool) -> list[tuple[str, int | None]]:
    with zipfile.ZipFile(path) as archive:
        return [
            (entry.filename, entry.file_size)
            for entry in archive.infolist()
            if not entry.is_dir() and (
                include_all or Path(entry.filename).suffix.lower() in VIDEO_EXTENSIONS
            )
        ]


def list_external(
    path: Path, include_all: bool, *, pass_fds: tuple[int, ...] = (),
) -> list[tuple[str, int | None]]:
    commands = (
        ("7zz", ["l", "-slt", "--", str(path)]),
        ("7z", ["l", "-slt", "--", str(path)]),
        ("unrar", ["lb", "-p-", str(path)]),
        ("rar", ["lb", "-p-", str(path)]),
        ("bsdtar", ["-tf", str(path)]),
    )
    for executable, arguments in commands:
        binary = shutil.which(executable)
        if not binary:
            continue
        result = subprocess.run(
            [binary, *arguments], capture_output=True, text=True, check=False,
            pass_fds=pass_fds,
        )
        if result.returncode != 0:
            continue
        if executable in {"7zz", "7z"}:
            entries: list[tuple[str, int | None]] = []
            for block in result.stdout.split("\n\n"):
                fields = dict(
                    line.split(" = ", 1)
                    for line in block.splitlines()
                    if " = " in line
                )
                name = fields.get("Path", "")
                if name and fields.get("Folder") != "+" and (
                    include_all or Path(name).suffix.lower() in VIDEO_EXTENSIONS
                ):
                    try:
                        size = int(fields["Size"])
                    except (KeyError, ValueError):
                        size = None
                    entries.append((name, size))
            return entries
        return [
            (name, None)
            for name in result.stdout.splitlines()
            if name and (include_all or Path(name).suffix.lower() in VIDEO_EXTENSIONS)
        ]
    raise RuntimeError("no working RAR listing utility found (7z, unrar, rar, bsdtar)")


def inspect(
    path: Path, include_all: bool = False, *, pass_fds: tuple[int, ...] = (),
    display_path: Path | None = None,
) -> str:
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"archive path must be an existing absolute file: {path}")
    if path.suffix.lower() == ".zip":
        entries = list_zip(path, include_all)
    elif path.suffix.lower() == ".rar":
        entries = list_external(path, include_all, pass_fds=pass_fds)
    else:
        raise ValueError(f"unsupported archive type: {path.suffix}")
    label = "entries" if include_all else "video_entries"
    lines = [f"archive={display_path or path}", f"{label}={len(entries)}"]
    lines.extend(
        f"{size if size is not None else '?'}\t{name}" for name, size in entries
    )
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    include_all = len(argv) == 3 and argv[1] == "--all"
    path_arg = argv[2] if include_all else argv[1] if len(argv) == 2 else ""
    if not path_arg:
        print("usage: inspect_archive.py [--all] ABSOLUTE_ARCHIVE_PATH", file=sys.stderr)
        return 2
    try:
        path = Path(path_arg).expanduser()
        preflight([path], False)
        with PinnedPaths([path]) as pinned:
            output = inspect(
                pinned.resolve(path), include_all,
                pass_fds=tuple(pinned.fds.values()), display_path=path,
            )
            pinned.recheck()
        print(output)
        return 0
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

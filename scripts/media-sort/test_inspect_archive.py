#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from inspect_archive import inspect


with tempfile.TemporaryDirectory() as temporary:
    path = Path(temporary) / "season.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Season 1/Episode 01.mkv", b"video bytes")
        archive.writestr("Season 1/readme.txt", b"not a video")
    output = inspect(path)
    assert "video_entries=1" in output, output
    assert "11\tSeason 1/Episode 01.mkv" in output, output
    assert "readme.txt" not in output, output
    all_output = inspect(path, include_all=True)
    assert "entries=2" in all_output, all_output
    assert "readme.txt" in all_output, all_output

print("PASS archive video listing without extraction")

#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import io
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import inspect_archive as MODULE


with tempfile.TemporaryDirectory() as temporary:
    path = Path(temporary) / "season.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Season 1/Episode 01.mkv", b"video bytes")
        archive.writestr("Season 1/readme.txt", b"not a video")
    output = MODULE.inspect(path)
    assert "video_entries=1" in output, output
    assert "11\tSeason 1/Episode 01.mkv" in output, output
    assert "readme.txt" not in output, output
    all_output = MODULE.inspect(path, include_all=True)
    assert "entries=2" in all_output, all_output
    assert "readme.txt" in all_output, all_output

    calls = {}

    class FakePinnedPaths:
        def __init__(self, paths):
            calls["pin_paths"] = list(paths)
            self.fds = {str(path.parent): 73}

        def __enter__(self):
            return self

        def resolve(self, target):
            calls["resolve"] = target
            return Path("/proc/self/fd/73") / path.name

        def recheck(self):
            calls["rechecked"] = True

        def __exit__(self, *_args):
            return None

    def fake_inspect(target, include_all, *, pass_fds, display_path):
        calls["inspect"] = (target, include_all, pass_fds, display_path)
        return "archive inspection result"

    output = io.StringIO()
    old_preflight = MODULE.preflight
    old_pinned_paths = MODULE.PinnedPaths
    old_inspect = MODULE.inspect
    try:
        MODULE.preflight = lambda paths, write=False: calls.setdefault(
            "preflight", (list(paths), write),
        )
        MODULE.PinnedPaths = FakePinnedPaths
        MODULE.inspect = fake_inspect
        with contextlib.redirect_stdout(output):
            result = MODULE.main(["inspect_archive.py", str(path)])
    finally:
        MODULE.preflight = old_preflight
        MODULE.PinnedPaths = old_pinned_paths
        MODULE.inspect = old_inspect
    assert result == 0
    assert calls["preflight"] == ([path], False)
    assert calls["pin_paths"] == [path] and calls["rechecked"] is True
    assert calls["inspect"] == (
        Path("/proc/self/fd/73") / path.name, False, (73,), path,
    )
    assert output.getvalue().strip() == "archive inspection result"

    output = io.StringIO()
    old_preflight = MODULE.preflight
    old_inspect = MODULE.inspect
    try:
        def reject_offline_mount(_paths, _write=False):
            raise RuntimeError("expected one active mount; found 0")

        MODULE.preflight = reject_offline_mount
        MODULE.inspect = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("archive read started before mount preflight"),
        )
        with contextlib.redirect_stderr(output):
            result = MODULE.main(["inspect_archive.py", str(path)])
    finally:
        MODULE.preflight = old_preflight
        MODULE.inspect = old_inspect
    assert result == 1 and "found 0" in output.getvalue(), output.getvalue()

print("PASS archive listing uses a checked mount pin and stops on offline mounts")

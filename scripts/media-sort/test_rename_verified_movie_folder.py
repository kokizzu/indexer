#!/usr/bin/env python3
"""Regression checks for verified removal of a resolved raw-folder marker."""

from pathlib import Path
import errno
import tempfile
from unittest.mock import patch

import rename_verified_movie_folder as MODULE


def main() -> None:
    with tempfile.TemporaryDirectory() as temp:
        library = Path(temp)
        source = library / "Through the Fire 2018 [w0]=raw"
        release = source / "Through The Fire 2018 720p"
        release.mkdir(parents=True)
        video = release / "Through The Fire 2018.mkv"
        subtitle = release / "Through The Fire 2018.srt"
        video.write_bytes(b"verified video fixture")
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n"
            "This is the story of the fire and you are here.\n",
            encoding="utf-8",
        )

        plan = MODULE.make_plan(source, subtitle, [])
        destination = library / "Through the Fire 2018 [w0]"
        assert plan["destination"] == str(destination)
        assert sum(item["kind"] == "file" for item in plan["entries"]) == 2
        assert MODULE.verify_english_srt(subtitle)
        with patch.object(
            MODULE,
            "_renameat2_noreplace",
            side_effect=OSError(errno.EINVAL, "renameat2 unsupported"),
        ):
            assert MODULE.apply_plan(plan, []) == destination
        assert MODULE.verify_plan(plan, [])
        assert not source.exists()
        assert video.name in {Path(item["path"]).name for item in plan["entries"]}

    with tempfile.TemporaryDirectory() as temp:
        library = Path(temp)
        source = library / "Foreign Film [w0]=raw"
        source.mkdir()
        video = source / "Foreign Film.mkv"
        subtitle = source / "Foreign Film.srt"
        video.write_bytes(b"video")
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nBonjour, merci.\n", encoding="utf-8")

        try:
            MODULE.make_plan(source, subtitle, [video])
        except ValueError as exc:
            assert "qB-managed" in str(exc)
        else:
            raise AssertionError("qB-owned folder must not be renamed")

        try:
            MODULE.make_plan(source, subtitle, [])
        except ValueError as exc:
            assert "English" in str(exc)
        else:
            raise AssertionError("non-English subtitle must not clear the raw marker")

    with tempfile.TemporaryDirectory() as temp:
        library = Path(temp)
        source = library / "Changed Film [w0]=raw"
        source.mkdir()
        video = source / "Changed Film.mkv"
        subtitle = source / "Changed Film.srt"
        video.write_bytes(b"original video")
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nThis is the original subtitle for you and me.\n",
            encoding="utf-8",
        )
        plan = MODULE.make_plan(source, subtitle, [])
        video.write_bytes(b"changed video")
        try:
            MODULE.apply_plan(plan, [])
        except ValueError as exc:
            assert "changed since plan" in str(exc)
        else:
            raise AssertionError("changed source must not be renamed")
        assert source.is_dir()
        assert not (library / "Changed Film [w0]").exists()

    with tempfile.TemporaryDirectory() as temp:
        library = Path(temp)
        source = library / "Collision Film [w0]=raw"
        source.mkdir()
        video = source / "Collision Film.mkv"
        subtitle = source / "Collision Film.srt"
        video.write_bytes(b"video")
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nThis is English text for you and me.\n",
            encoding="utf-8",
        )
        plan = MODULE.make_plan(source, subtitle, [])
        destination = library / "Collision Film [w0]"
        destination.mkdir()
        sentinel = destination / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        try:
            MODULE.apply_plan(plan, [])
        except ValueError as exc:
            assert "destination already exists" in str(exc)
        else:
            raise AssertionError("an existing destination must not be overwritten")
        assert source.is_dir()
        assert sentinel.read_text(encoding="utf-8") == "keep"

    print("PASS raw-folder rename, content preservation, English subtitle/qB gates, stale-plan rejection, and collision protection")


if __name__ == "__main__":
    main()

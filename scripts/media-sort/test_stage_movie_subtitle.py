#!/usr/bin/env python3
"""Regression tests for safe staging of an English movie subtitle."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
from unittest import TestCase, main
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("stage_movie_subtitle.py")
SPEC = importlib.util.spec_from_file_location("stage_movie_subtitle", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


VALID_SRT = """1
00:00:01,000 --> 00:00:02,000
This is an English subtitle for the film.
"""


class StageMovieSubtitleTest(TestCase):
    def test_installs_validated_srt_without_changing_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "download.srt"
            destination = root / "Movie 2025 [w0]=raw"
            destination.mkdir()
            source.write_text(VALID_SRT, encoding="utf-8")
            with patch.object(MODULE.sorter, "preflight_media_paths") as preflight:
                result = MODULE.stage_english_srt(source, destination, "Movie.en.srt")
            target = destination / "Movie.en.srt"
            self.assertEqual(target.read_bytes(), source.read_bytes())
            self.assertEqual(result["destination"], str(target))
            self.assertEqual(preflight.call_count, 2)

    def test_refuses_to_overwrite_existing_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "download.srt"
            destination = root / "Movie [w0]=raw"
            destination.mkdir()
            source.write_text(VALID_SRT, encoding="utf-8")
            target = destination / "Movie.en.srt"
            target.write_text("existing", encoding="utf-8")
            with patch.object(MODULE.sorter, "preflight_media_paths"):
                with self.assertRaisesRegex(ValueError, "destination already exists"):
                    MODULE.stage_english_srt(source, destination, target.name)
            self.assertEqual(target.read_text(encoding="utf-8"), "existing")

    def test_mount_failure_prevents_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "download.srt"
            destination = root / "Movie [w0]=raw"
            destination.mkdir()
            source.write_text(VALID_SRT, encoding="utf-8")
            with patch.object(
                MODULE.sorter,
                "preflight_media_paths",
                side_effect=RuntimeError("mount mismatch"),
            ):
                with self.assertRaisesRegex(RuntimeError, "mount mismatch"):
                    MODULE.stage_english_srt(source, destination, "Movie.en.srt")
            self.assertEqual(list(destination.iterdir()), [])


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Regression tests for exact rename-only media folder operations."""

import importlib.util
from pathlib import Path
import sys
import tempfile


SCRIPT = Path(__file__).with_name("rename_media_folder.py")
SPEC = importlib.util.spec_from_file_location("rename_media_folder_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class EmptyQbt:
    def info(self):
        return []


class RecordingPinnedPaths:
    def __init__(self, paths, write=False):
        self.paths = [Path(path) for path in paths]
        self.write = write
        self.active = False

    def __enter__(self):
        self.active = True
        return self

    def resolve(self, path):
        return Path(path)

    def recheck(self):
        assert self.active

    def __exit__(self, _exc_type, _exc, _traceback):
        self.active = False
        return False


def test_rename_preserves_nested_extras_and_is_resumable() -> None:
    old_qbt = MODULE.sorter.QbtClient
    old_preflight = MODULE.sorter.preflight_media_paths
    old_pinned = MODULE.PinnedPaths
    try:
        MODULE.sorter.QbtClient = EmptyQbt
        MODULE.sorter.preflight_media_paths = lambda *_args, **_kwargs: []
        MODULE.PinnedPaths = RecordingPinnedPaths
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "old season title [12Ew0]"
            destination = root / "new title S01 [12Ew0]"
            episode = source / "episode.mkv"
            extra = source / "Extras" / "NCOP.mkv"
            episode.parent.mkdir(parents=True)
            episode.write_bytes(b"episode-content")
            extra.parent.mkdir()
            extra.write_bytes(b"extra-content")
            plan_path = root / "plan.json"
            plan = MODULE.build_plan(source, destination, [])
            MODULE.atomic_json(plan_path, plan)
            MODULE.apply(plan_path)
            MODULE.verify(plan_path)
            assert not source.exists()
            assert (destination / "episode.mkv").read_bytes() == b"episode-content"
            assert (destination / "Extras" / "NCOP.mkv").read_bytes() == b"extra-content"
            MODULE.apply(plan_path)
    finally:
        MODULE.sorter.QbtClient = old_qbt
        MODULE.sorter.preflight_media_paths = old_preflight
        MODULE.PinnedPaths = old_pinned


def test_plan_rejects_qbt_owned_source_and_colliding_destination() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "source"
        destination = root / "destination"
        source.mkdir()
        (source / "episode.mkv").write_bytes(b"episode")
        destination.mkdir()
        try:
            MODULE.build_plan(source, destination, [])
        except FileExistsError:
            pass
        else:
            raise AssertionError("destination collision must be rejected")
        try:
            MODULE.build_plan(source, root / "new", [{"content_path": str(source)}])
        except ValueError as exc:
            assert "qB owns source" in str(exc)
        else:
            raise AssertionError("qB-owned source must be rejected")


def test_apply_rejects_changed_manifest() -> None:
    old_qbt = MODULE.sorter.QbtClient
    old_preflight = MODULE.sorter.preflight_media_paths
    old_pinned = MODULE.PinnedPaths
    try:
        MODULE.sorter.QbtClient = EmptyQbt
        MODULE.sorter.preflight_media_paths = lambda *_args, **_kwargs: []
        MODULE.PinnedPaths = RecordingPinnedPaths
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            video = source / "episode.mkv"
            video.write_bytes(b"before")
            plan_path = root / "plan.json"
            MODULE.atomic_json(plan_path, MODULE.build_plan(source, destination, []))
            video.write_bytes(b"changed")
            try:
                MODULE.apply(plan_path)
            except ValueError as exc:
                assert "changed since plan" in str(exc)
            else:
                raise AssertionError("changed folder must be rejected")
            assert source.is_dir() and not destination.exists()
    finally:
        MODULE.sorter.QbtClient = old_qbt
        MODULE.sorter.preflight_media_paths = old_preflight
        MODULE.PinnedPaths = old_pinned


def main() -> None:
    test_rename_preserves_nested_extras_and_is_resumable()
    test_plan_rejects_qbt_owned_source_and_colliding_destination()
    test_apply_rejects_changed_manifest()


if __name__ == "__main__":
    main()

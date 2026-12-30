#!/usr/bin/env python3
"""Regression tests for exact rename-only media folder operations."""

import importlib.util
import sqlite3
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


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
            extra.write_bytes(b"another-content")
            plan_path = root / "plan.json"
            plan = MODULE.build_plan(source, destination, [])
            MODULE.atomic_json(plan_path, plan)
            gate = MODULE.gate
            with patch.object(gate, "ROOT", root), sqlite3.connect(root / "receipts.sqlite") as db:
                gate.ensure_receipt_schema(db)
                gate.remember_file_identity(db, episode, episode.stat(), "known")
                # Same size, but the recorded inode belongs to another file.
                gate.remember_file_identity(db, extra, episode.stat(), "stale")
                db.commit()
                MODULE.apply(plan_path)
                moved = destination / "episode.mkv"
                other = destination / "Extras" / "NCOP.mkv"
                assert gate.identity_digest(db, moved, moved.stat()) == "known"
                assert gate.identity_digest(db, other, other.stat()) is None
            MODULE.verify(plan_path)
            assert not source.exists()
            assert (destination / "episode.mkv").read_bytes() == b"episode-content"
            assert (destination / "Extras" / "NCOP.mkv").read_bytes() == b"another-content"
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


def test_shared_save_root_requires_disjoint_manifest_at_both_stages() -> None:
    with tempfile.TemporaryDirectory() as temp, patch.object(MODULE.sorter, "QbtClient") as client:
        root = Path(temp)
        source = root / "Spirit Circle S01 [7of_w0]=check"
        dest = root / "Spirit Circle S01 [7of_w0]"
        source.mkdir()
        (source / "01.mkv").write_bytes(b"episode")
        info = {"hash": "a" * 40, "content_path": str(root), "save_path": str(root)}
        qb = client.return_value
        qb.info.return_value = [info]
        qb.files.return_value = [{"name": "Other/01.mkv"}]
        plan = root / "plan.json"
        MODULE.atomic_json(plan, MODULE.build_plan(source, dest, [info]))
        for files in ([], [{"name": "../outside"}], [{"name": str(source)}],
                      [{"name": source.name + "/01.mkv", "priority": 0}],
                      [{"name": dest.name + "/02.mkv"}]):
            qb.files.return_value = files
            with patch.object(MODULE.sorter, "preflight_media_paths"):
                try:
                    MODULE.apply(plan)
                except ValueError:
                    pass
                else:
                    raise AssertionError("ambiguous or overlapping manifest accepted")
            assert source.is_dir() and not dest.exists()
        qb.files.return_value = [{"name": "Other/01.mkv"}]
        with patch.object(MODULE.sorter, "preflight_media_paths"), patch.object(
            MODULE, "PinnedPaths", RecordingPinnedPaths
        ):
            MODULE.apply(plan)
            MODULE.verify(plan)


def test_alias_coverage_supersession():
    with tempfile.TemporaryDirectory() as temp, patch.object(MODULE, "PinnedPaths", RecordingPinnedPaths):
        root = Path(temp)
        src = root / "Tensei Elf S01 [1of_w0]"
        dst = root / "Tensei Elf, The Reincarnated Elf S01 [1of_w0]"
        src.mkdir()
        (src / "01.mkv").write_bytes(b"episode")
        plan = MODULE.build_plan(src, dst, [])
        src.rename(dst)
        plan["applied"] = True
        db = root / "test.sqlite"
        with sqlite3.connect(db) as conn:
            conn.executescript((MODULE.REPO / "mediaops/schema.sql").read_text())
            conn.execute("INSERT INTO media_ops_moves VALUES ('external-path-1','reconcile',?,?,?,1,?)",
                         (str(src), str(dst), str(dst), "2026-12-31T01:35:00Z"))
            for folder, minute in [(src, 30), (dst, 40)]:
                conn.execute("INSERT INTO media_ops_followups VALUES (?, 'episode-coverage', 1, 'review', ?, ?)",
                             (str(folder), "Contiguous so far; authoritative total unknown", f"2026-12-31T01:{minute}:00Z"))
            conn.commit()
            token = MODULE.alias_coverage(db, plan)["token"]
            def reject():
                try:
                    MODULE.alias_coverage(db, plan, token)
                except ValueError:
                    return
                raise AssertionError("accepted changed alias evidence")

            src.mkdir()
            reject()
            src.rmdir()
            conn.execute("UPDATE media_ops_moves SET indexed=0")
            conn.commit()
            reject()
            conn.execute("UPDATE media_ops_moves SET indexed=1")
            conn.execute("UPDATE media_ops_followups SET generation=2 WHERE scope=?", (str(dst),))
            conn.commit()
            reject()
            token = MODULE.alias_coverage(db, plan)["token"]
            MODULE.alias_coverage(db, plan, token)
            reject()
            assert dict(conn.execute("SELECT scope,state FROM media_ops_followups")) == {
                str(src): "superseded", str(dst): "review"}


def test_coverage_after_total_rename():
    with tempfile.TemporaryDirectory() as temp, patch.object(MODULE, "PinnedPaths", RecordingPinnedPaths):
        root = Path(temp)
        old = root / "Spirit Circle S01 2026 [7of_w0]"
        checked = root / (old.name + "=check")
        new = root / "Spirit Circle S01 2026 [7of18Ew0]"
        checked.mkdir()
        for n in range(1, 8):
            (checked / f"[SubsPlease] Spirit Circle - {n:02} (480p) [00000000].mkv").write_bytes(b"episode")
        plan = MODULE.build_plan(checked, old, [])
        plan["applied"] = True
        checked.rename(new)
        db = root / "test.sqlite"
        with sqlite3.connect(db) as conn:
            conn.executescript((MODULE.REPO / "mediaops/schema.sql").read_text())
            conn.execute("INSERT INTO media_ops_moves VALUES ('external-path-2','reconcile',?,?,?,1,?)",
                         (str(old), str(new), str(new), "2026-12-31T01:35:00Z"))
            schedule = ("Unqueued: none; scheduled: 8,9,10,11,12,13,14,15,16,17,18; "
                        "qB: none; stalled 7d: none; verify library aliases and total")
            for folder, minute, reason in [(old, 30, "Contiguous so far; authoritative total unknown"),
                                           (new, 40, schedule)]:
                conn.execute("INSERT INTO media_ops_followups VALUES (?, 'episode-coverage', 1, 'review', ?, ?)",
                             (str(folder), reason, f"2026-12-31T01:{minute}:00Z"))
            conn.commit()
            token = MODULE.alias_coverage(db, plan, scheduled=new)["token"]
            conn.execute("UPDATE media_ops_followups SET reason='Unqueued: 8' WHERE scope=?", (str(new),))
            conn.commit()
            try:
                MODULE.alias_coverage(db, plan, token, scheduled=new)
            except ValueError:
                pass
            else:
                raise AssertionError("accepted changed schedule")
            conn.execute("UPDATE media_ops_followups SET reason=? WHERE scope=?", (schedule, str(new)))
            conn.commit()
            MODULE.alias_coverage(db, plan, token, scheduled=new)
            assert dict(conn.execute("SELECT scope,state FROM media_ops_followups")) == {
                str(old): "superseded", str(new): "review"}


def main() -> None:
    test_coverage_after_total_rename()
    test_alias_coverage_supersession()
    test_shared_save_root_requires_disjoint_manifest_at_both_stages()
    test_rename_preserves_nested_extras_and_is_resumable()
    test_plan_rejects_qbt_owned_source_and_colliding_destination()
    test_apply_rejects_changed_manifest()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as cache, patch.object(MODULE.gate, "ROOT", Path(cache)):
        main()

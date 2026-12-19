from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("relocate_legacy_movie_ops.py")
SPEC = importlib.util.spec_from_file_location("relocate_legacy_movie_ops", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MIGRATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATOR)


class LegacyMovieOpsRelocationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.repo = base / "indexer"
        self.repo.mkdir()
        self.source = base / "movie-ops"
        (self.source / ".log" / "batch").mkdir(parents=True)
        (self.source / "empty").mkdir()
        (self.source / ".log" / "batch" / "result.log").write_bytes(b"verified log\n" * 2000)
        (self.source / "Makefile").write_text("all:\n\ttrue\n", encoding="ascii")
        (self.source / ".tools-link").symlink_to("Makefile")
        self.destination = "state/media-sort/legacy-movie-ops"
        self.destination_path = self.repo / self.destination
        self.alias = base / "movie-ops-alias"
        self.alias.symlink_to(self.source)
        self.plan_path = self.repo / "state/media-sort/relocation.json"

    def plan(self):
        return MIGRATOR.create_plan(
            self.repo,
            self.source,
            self.destination,
            self.alias,
            self.plan_path,
        )

    def test_copy_verify_and_retire_preserves_full_tree_and_removes_alias(self) -> None:
        plan = self.plan()
        MIGRATOR.copy_plan(self.repo, plan)
        MIGRATOR.verify_copy(plan)
        MIGRATOR.retire_sources(plan)
        MIGRATOR.verify_retired(plan)

        self.assertFalse(self.source.exists())
        self.assertFalse(self.alias.is_symlink())
        self.assertEqual(
            (self.destination_path / ".log" / "batch" / "result.log").read_bytes(),
            b"verified log\n" * 2000,
        )
        self.assertTrue((self.destination_path / "empty").is_dir())
        self.assertEqual((self.destination_path / ".tools-link").readlink(), Path("Makefile"))

    def test_changed_source_is_not_copied_or_retired(self) -> None:
        plan = self.plan()
        (self.source / "Makefile").write_text("changed\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "source (type or size|content) changed"):
            MIGRATOR.copy_plan(self.repo, plan)
        self.assertTrue(self.source.is_dir())
        self.assertTrue(self.alias.is_symlink())

    def test_unplanned_destination_entry_blocks_copy(self) -> None:
        plan = self.plan()
        self.destination_path.mkdir(parents=True)
        (self.destination_path / "keep-me").write_text("not ours", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "unplanned or changed destination"):
            MIGRATOR.copy_plan(self.repo, plan)
        self.assertTrue(self.source.is_dir())

    def test_retirement_can_resume_after_source_tree_is_already_gone(self) -> None:
        plan = self.plan()
        MIGRATOR.copy_plan(self.repo, plan)
        MIGRATOR.verify_copy(plan)
        import shutil

        shutil.rmtree(self.source)
        MIGRATOR.retire_sources(plan)
        self.assertFalse(self.alias.is_symlink())


if __name__ == "__main__":
    unittest.main()

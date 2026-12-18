import json
import tempfile
import unittest
from pathlib import Path

from scripts.media_sort_migrate import (
    LEGACY_SORT_FILES,
    apply_plan,
    copy_plan,
    create_plan,
    create_plan_from_manifest,
    legacy_manifest,
    load_plan,
    retire_sources,
    verify_copy_plan,
    verify_plan,
)


class MediaSortMigrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.source = self.root / "legacy.sh"
        self.source.write_bytes(b"#!/bin/sh\nprintf 'fixture\\n'\n")
        self.manifest = self.root / "manifest.json"
        self.plan_path = self.repo / "state" / "migration.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "source": str(self.source),
                            "destination": "scripts/media-sort/legacy/legacy.sh",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_apply_verify_moves_exact_bytes(self):
        plan = create_plan(self.repo, self.manifest, self.plan_path)
        apply_plan(self.repo, plan)
        verify_plan(self.repo, load_plan(self.repo, self.plan_path))
        destination = self.repo / "scripts/media-sort/legacy/legacy.sh"
        self.assertFalse(self.source.exists())
        self.assertEqual(destination.read_bytes(), b"#!/bin/sh\nprintf 'fixture\\n'\n")
        self.assertEqual(destination.stat().st_mode & 0o111, 0)

    def test_apply_rejects_source_changed_after_plan(self):
        plan = create_plan(self.repo, self.manifest, self.plan_path)
        self.source.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "source changed since plan"):
            apply_plan(self.repo, plan)
        self.assertTrue(self.source.exists())
        self.assertFalse((self.repo / "scripts/media-sort/legacy/legacy.sh").exists())

    def test_copy_verify_then_retire_preserves_rollback_until_verified(self):
        plan = create_plan(self.repo, self.manifest, self.plan_path)
        copy_plan(self.repo, plan)
        verify_copy_plan(self.repo, plan)
        destination = self.repo / "scripts/media-sort/legacy/legacy.sh"
        self.assertTrue(self.source.is_file())
        self.assertEqual(destination.read_bytes(), self.source.read_bytes())

        destination.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "destination hash or size mismatch"):
            retire_sources(self.repo, plan)
        self.assertTrue(self.source.is_file())

        destination.write_bytes(b"#!/bin/sh\nprintf 'fixture\\n'\n")
        retire_sources(self.repo, plan)
        verify_plan(self.repo, load_plan(self.repo, self.plan_path))
        self.assertFalse(self.source.exists())

    def test_legacy_sort_manifest_lists_only_required_runtime_files(self):
        legacy = self.root / "legacy"
        for relative, _ in LEGACY_SORT_FILES:
            source = legacy / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(relative, encoding="utf-8")

        manifest = legacy_manifest(legacy)
        plan = create_plan_from_manifest(self.repo, manifest, self.plan_path)
        self.assertEqual(len(plan["items"]), 6)
        self.assertEqual(
            {item["destination"] for item in plan["items"]},
            {
                "scripts/media-sort/sort_finished_qbt_current.py",
                "scripts/media-sort/media_integrity_gate.py",
                "scripts/media-sort/media_library_roots.py",
                "scripts/media-sort/test_sort_finished_qbt_current.py",
                "scripts/media-sort/canonicalize_sort_finished_qbt_plan.py",
                "data/media-sort/asnew_title_alias_manual.tsv",
            },
        )


if __name__ == "__main__":
    unittest.main()

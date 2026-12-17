import json
import tempfile
import unittest
from pathlib import Path

from scripts.media_sort_migrate import apply_plan, create_plan, load_plan, verify_plan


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


if __name__ == "__main__":
    unittest.main()

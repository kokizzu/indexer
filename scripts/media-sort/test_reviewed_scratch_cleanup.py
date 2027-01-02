from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("reviewed_scratch_cleanup.py")


def run(
    mode: str,
    root: Path,
    digest: str = "",
    consumers_checked: bool = False,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if consumers_checked:
        environment["SCRATCH_CONSUMERS_CHECKED"] = "1"
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), mode, str(root), digest],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


class ReviewedScratchCleanupTests(unittest.TestCase):
    def test_apply_removes_only_one_unchanged_reviewed_private_scratch_file(self) -> None:
        with tempfile.NamedTemporaryFile(
            prefix="indexer-scratch-file-", dir="/tmp", delete=False
        ) as temporary:
            target = Path(temporary.name)
            temporary.write(b"private status response")
        try:
            planned = run("plan-file", target)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)
            self.assertEqual(manifest["path"], str(target))
            self.assertEqual(manifest["size"], 23)

            no_consumer_check = run("apply-file", target, manifest["manifest_sha256"])
            self.assertNotEqual(no_consumer_check.returncode, 0)
            self.assertTrue(target.exists())

            applied = run(
                "apply-file", target, manifest["manifest_sha256"], consumers_checked=True
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(target.exists())

            verified = run("verify-file", target, manifest["manifest_sha256"])
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertIn('"verified": true', verified.stdout)
        finally:
            target.unlink(missing_ok=True)

    def test_secure_locks_owned_direct_child_scratch_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
            root = Path(temporary)
            (root / "one.log").write_bytes(b"first")
            os.chmod(root, 0o755)

            locked = run("secure", root)
            self.assertEqual(locked.returncode, 0, locked.stderr)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)

            planned = run("plan", root)
            self.assertEqual(planned.returncode, 0, planned.stderr)

    def test_apply_file_refuses_changed_reviewed_scratch(self) -> None:
        with tempfile.NamedTemporaryFile(
            prefix="indexer-scratch-file-", dir="/tmp", delete=False
        ) as temporary:
            target = Path(temporary.name)
            temporary.write(b"before")
        try:
            planned = run("plan-file", target)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)

            target.write_bytes(b"after")
            applied = run(
                "apply-file", target, manifest["manifest_sha256"], consumers_checked=True
            )
            self.assertNotEqual(applied.returncode, 0)
            self.assertEqual(target.read_bytes(), b"after")
        finally:
            target.unlink(missing_ok=True)

    def test_apply_removes_only_the_unchanged_reviewed_private_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
            root = Path(temporary)
            (root / "one.log").write_bytes(b"first")
            (root / "two.tsv").write_bytes(b"second")

            planned = run("plan", root)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)
            self.assertEqual(manifest["file_count"], 2)
            self.assertEqual(manifest["total_bytes"], 11)
            self.assertEqual(
                {entry["path"] for entry in manifest["files"]},
                {str(root / "one.log"), str(root / "two.tsv")},
            )

            applied = run("apply", root, manifest["manifest_sha256"], consumers_checked=True)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(root.exists())

            verified = run("verify", root, manifest["manifest_sha256"])
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertIn('"verified": true', verified.stdout)

    def test_apply_refuses_changed_or_unreviewed_selection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
            root = Path(temporary)
            first = root / "one.log"
            first.write_bytes(b"first")
            planned = run("plan", root)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)

            (root / "unexpected.log").write_bytes(b"not selected")
            applied = run("apply", root, manifest["manifest_sha256"], consumers_checked=True)
            self.assertNotEqual(applied.returncode, 0)
            self.assertTrue(first.exists())
            self.assertTrue((root / "unexpected.log").exists())

    def test_apply_requires_explicit_consumer_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
            root = Path(temporary)
            target = root / "one.log"
            target.write_bytes(b"first")
            planned = run("plan", root)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)
            applied = run("apply", root, manifest["manifest_sha256"])
            self.assertNotEqual(applied.returncode, 0)
            self.assertTrue(target.exists())

    def test_apply_refuses_modified_reviewed_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
            root = Path(temporary)
            target = root / "one.log"
            target.write_bytes(b"first")
            planned = run("plan", root)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            manifest = json.loads(planned.stdout)

            target.write_bytes(b"changed")
            applied = run("apply", root, manifest["manifest_sha256"], consumers_checked=True)
            self.assertNotEqual(applied.returncode, 0)
            self.assertEqual(target.read_bytes(), b"changed")

    def test_plan_refuses_hidden_and_nested_entries(self) -> None:
        for entry_name in (".recovery.log", "nested"):
            with self.subTest(entry_name=entry_name):
                with tempfile.TemporaryDirectory(prefix="indexer-scratch-cleanup-") as temporary:
                    root = Path(temporary)
                    entry = root / entry_name
                    if entry_name == "nested":
                        entry.mkdir()
                    else:
                        entry.write_bytes(b"preserve")
                    planned = run("plan", root)
                    self.assertNotEqual(planned.returncode, 0)
                    self.assertTrue(entry.exists())


if __name__ == "__main__":
    unittest.main()

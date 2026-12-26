#!/usr/bin/env python3
"""Regression tests for the private local backup scheduler override."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("backup-scheduler-config.py")
SPEC = importlib.util.spec_from_file_location("backup_scheduler_config", SCRIPT)
assert SPEC and SPEC.loader
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)


class DisableLocalSchedulerTest(unittest.TestCase):
    def test_disables_flag_preserves_other_config_and_secures_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env.override"
            path.write_text("PASSWORD=do-not-display\nBACKUP_SCHEDULER_ENABLED=true\n", encoding="utf-8")
            path.chmod(0o664)

            CONFIG.disable_local_scheduler(path)

            self.assertEqual(path.read_text(encoding="utf-8"), "PASSWORD=do-not-display\nBACKUP_SCHEDULER_ENABLED=false\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_appends_flag_without_replacing_other_config(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env.override"
            path.write_text("PASSWORD=private", encoding="utf-8")

            CONFIG.disable_local_scheduler(path)

            self.assertEqual(path.read_text(encoding="utf-8"), "PASSWORD=private\nBACKUP_SCHEDULER_ENABLED=false\n")

    def test_refuses_symlink_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = root / "real.env"
            original.write_text("PASSWORD=private\n", encoding="utf-8")
            path = root / ".env.override"
            path.symlink_to(original)

            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                CONFIG.disable_local_scheduler(path)

            self.assertEqual(original.read_text(encoding="utf-8"), "PASSWORD=private\n")

    def test_refuses_duplicate_flag_without_modifying_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env.override"
            original = "BACKUP_SCHEDULER_ENABLED=true\nBACKUP_SCHEDULER_ENABLED=true\n"
            path.write_text(original, encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "duplicate"):
                CONFIG.disable_local_scheduler(path)

            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_plan_reports_only_key_action_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env.override"
            path.write_text("PASSWORD=never-print-this\n", encoding="utf-8")
            path.chmod(0o664)

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                CONFIG.plan_local_scheduler_disable(path)

            self.assertIn("BACKUP_SCHEDULER_ENABLED=false", output.getvalue())
            self.assertNotIn("never-print-this", output.getvalue())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o664)
            self.assertEqual(path.read_text(encoding="utf-8"), "PASSWORD=never-print-this\n")


if __name__ == "__main__":
    unittest.main()

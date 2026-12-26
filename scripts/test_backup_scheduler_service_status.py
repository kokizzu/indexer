#!/usr/bin/env python3
"""Regression tests for the live backup scheduler status reader."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).with_name("backup-scheduler-service-status.py")
SPEC = importlib.util.spec_from_file_location("backup_scheduler_service_status", SCRIPT)
assert SPEC and SPEC.loader
STATUS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STATUS)


class LatestSchedulerStatusTest(unittest.TestCase):
    def test_uses_newest_matching_startup_record(self) -> None:
        lines = [
            "Dec 26 17:07:15 host indexer[41]: backup scheduler started: automatic incremental backup enabled at 05:00 local time",
            "Dec 26 18:29:05 host indexer[42]: backup scheduler disabled by BACKUP_SCHEDULER_ENABLED",
        ]

        self.assertEqual(STATUS.latest_scheduler_status(lines), ("Dec 26 18:29:05", "disabled"))

    def test_reports_missing_scheduler_record(self) -> None:
        self.assertIsNone(STATUS.latest_scheduler_status(["unrelated Indexer log line"]))


if __name__ == "__main__":
    unittest.main()

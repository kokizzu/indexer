#!/usr/bin/env python3
"""Regression checks for the exact WD12 notifier retirement selection."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("retire_wd12_hourly_notifier.py")
SPEC = importlib.util.spec_from_file_location("retire_wd12_hourly_notifier", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class NotifierRetirementTests(unittest.TestCase):
    def test_selects_only_expected_units_and_exact_enablement_link(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            timer, service, enabled_link = MODULE.paths(home)
            timer.parent.mkdir(parents=True)
            enabled_link.parent.mkdir(parents=True)
            timer.write_text(MODULE.EXPECTED_TIMER, encoding="utf-8")
            service.write_text(MODULE.EXPECTED_SERVICE, encoding="utf-8")
            enabled_link.symlink_to(timer)
            self.assertEqual(MODULE.validate_units(home), (timer, service, enabled_link))

    def test_refuses_unexpected_enablement_link_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            timer, service, enabled_link = MODULE.paths(home)
            timer.parent.mkdir(parents=True)
            enabled_link.parent.mkdir(parents=True)
            timer.write_text(MODULE.EXPECTED_TIMER, encoding="utf-8")
            service.write_text(MODULE.EXPECTED_SERVICE, encoding="utf-8")
            enabled_link.symlink_to(home / "unrelated.timer")
            with self.assertRaisesRegex(RuntimeError, "unexpected target"):
                MODULE.validate_units(home)

    def test_refuses_unexpected_timer_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            timer, service, enabled_link = MODULE.paths(home)
            timer.parent.mkdir(parents=True)
            enabled_link.parent.mkdir(parents=True)
            timer.write_text(MODULE.EXPECTED_TIMER.replace("OnCalendar=hourly", "OnCalendar=daily"), encoding="utf-8")
            service.write_text(MODULE.EXPECTED_SERVICE, encoding="utf-8")
            enabled_link.symlink_to(timer)
            with self.assertRaisesRegex(RuntimeError, "unexpected contents"):
                MODULE.validate_units(home)

    def test_refuses_unexpected_service_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            timer, service, enabled_link = MODULE.paths(home)
            timer.parent.mkdir(parents=True)
            enabled_link.parent.mkdir(parents=True)
            timer.write_text(MODULE.EXPECTED_TIMER, encoding="utf-8")
            service.write_text(MODULE.EXPECTED_SERVICE.replace(" notify", " start"), encoding="utf-8")
            enabled_link.symlink_to(timer)
            with self.assertRaisesRegex(RuntimeError, "unexpected contents"):
                MODULE.validate_units(home)


if __name__ == "__main__":
    unittest.main()

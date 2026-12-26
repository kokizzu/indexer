#!/usr/bin/env python3
"""Regression tests for the backup SSHFS access guard."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("backup-sshfs-access.py")
SPEC = importlib.util.spec_from_file_location("backup_sshfs_access", SCRIPT)
assert SPEC and SPEC.loader
ACCESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ACCESS)


class ProcessUsersTest(unittest.TestCase):
    def test_process_users_finds_mount_descriptor_without_exposing_file_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc_root = root / "proc"
            process = proc_root / "101"
            fd_dir = process / "fd"
            fd_dir.mkdir(parents=True)
            (process / "comm").write_text("ffmpeg\n", encoding="utf-8")
            (process / "cwd").symlink_to(root / "elsewhere")
            (process / "root").symlink_to("/")
            (process / "exe").symlink_to("/usr/bin/ffmpeg")
            (fd_dir / "3").symlink_to("/media/kyz/sshglashtor/popos-backup/data.db")

            users = ACCESS.process_users(Path("/media/kyz/sshglashtor"), proc_root)

        self.assertEqual(users, [("101", "ffmpeg")])

    def test_process_users_ignores_unrelated_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc_root = root / "proc"
            process = proc_root / "102"
            fd_dir = process / "fd"
            fd_dir.mkdir(parents=True)
            (process / "comm").write_text("bash\n", encoding="utf-8")
            (process / "cwd").symlink_to(root / "elsewhere")
            (process / "root").symlink_to("/")
            (process / "exe").symlink_to("/usr/bin/bash")
            (fd_dir / "3").symlink_to(root / "local-file")

            users = ACCESS.process_users(Path("/media/kyz/sshflashtor"), proc_root)

        self.assertEqual(users, [])


if __name__ == "__main__":
    unittest.main()

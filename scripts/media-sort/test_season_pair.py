import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import season_pair as pair


class PairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "Series S01 [1Ew0]"
        self.keeper = Path(tmp.name) / "Series S01 [1Ew0]=unc"
        for root in self.source, self.keeper:
            (root / "Extras").mkdir(parents=True)
            (root / "episode.mkv").write_bytes(b"episode")
            (root / "Extras/menu.mkv").write_bytes(b"menu")
        self.plan = pair.inventory(self.source, self.keeper)
        self.guard = Mock()

    def apply(self):
        pair.apply(self.source, self.keeper, self.plan, pair.digest(self.plan), self.guard)

    def test_exact_selection_preserves_keeper_and_extras(self):
        self.apply()
        self.assertFalse(self.source.exists())
        self.assertEqual((self.keeper / "Extras/menu.mkv").read_bytes(), b"menu")
        self.assertEqual((self.keeper / "episode.mkv").read_bytes(), b"episode")
        self.assertGreaterEqual(self.guard.call_count, 2)

    def test_same_size_different_bytes_prevent_any_removal(self):
        (self.keeper / "episode.mkv").write_bytes(b"another")
        self.plan = pair.inventory(self.source, self.keeper)
        with self.assertRaises(ValueError):
            self.apply()
        self.assertTrue((self.source / "Extras/menu.mkv").exists())

    def test_changed_selection_or_unknown_extra_stops(self):
        with self.assertRaises(ValueError):
            pair.apply(self.source, self.keeper, self.plan, "invalid", self.guard)
        (self.source / "unique").touch()
        with self.assertRaises(ValueError):
            self.apply()
        self.assertTrue((self.source / "episode.mkv").exists())

    def test_consumer_appears_during_compare(self):
        self.guard.side_effect = [None, RuntimeError("new consumer")]
        with self.assertRaises(RuntimeError):
            self.apply()
        self.assertTrue((self.source / "episode.mkv").exists())
        self.assertTrue((self.source / "Extras/menu.mkv").exists())

    def test_late_subdirectory_symlink_does_not_remove_keeper(self):
        def replace_directory():
            (self.source / "Extras").rename(self.source / "Original")
            (self.source / "Extras").symlink_to(self.keeper / "Extras")

        with self.assertRaises(OSError):
            pair.apply(self.source, self.keeper, self.plan, pair.digest(self.plan),
                       self.guard, replace_directory)
        self.assertTrue((self.keeper / "Extras/menu.mkv").exists())

    def test_symlinks_and_nested_consumers(self):
        (self.keeper / "link").symlink_to(self.source)
        with self.assertRaises(ValueError):
            pair.inventory(self.source, self.keeper)
        self.guard.side_effect = RuntimeError("active")
        with self.assertRaises(RuntimeError):
            self.apply()
        self.assertTrue(self.source.exists())


if __name__ == "__main__":
    unittest.main()

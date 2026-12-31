import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import duplicate_movie_folder as folder


class MovieFolderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stage = root / "stage"
        alias = root / "link"
        alias.symlink_to(stage)
        name = "Example.2007[TGx]"
        self.source = stage / name
        self.source.mkdir(parents=True)
        self.keeper = root / "_w2007/Example [w0]/Example.2007.mkv"
        self.keeper.parent.mkdir(parents=True)
        self.keeper.write_bytes(b"film")
        self.video = self.source / self.keeper.name
        self.video.write_bytes(b"film")
        (self.source / folder.NOTE).write_bytes(bytes(718))
        self.key = "a" * 40
        self.client = Mock()
        self.client.info.return_value = [dict(hash=self.key, name=name, save_path=str(alias),
                                              content_path=str(alias / name), progress=1, state="stalledUP")]
        self.client.files.return_value = [dict(name=name + "/" + p.name, size=p.stat().st_size,
                                                progress=1, priority=1) for p in self.source.iterdir()]
        self.pins = Mock()
        self.pins.resolve.side_effect = lambda path: path
        self.receipt = dict(full_decode="pass", size=4, english_subtitle_streams=[2],
                            sha256=hashlib.sha256(b"film").hexdigest())
        self.enterContext(patch.multiple(folder, WESTERN_MOVIE_ROOT=root, WESTERN_DOWNLOAD_ALIAS=alias,
                                         ws_root_for=lambda _: stage, review_holds=lambda: {},
                                         consumers=Mock(return_value=[]),
                                         inspect_cached_receipt=Mock(return_value=self.receipt)))

    def plan(self):
        return folder.preview(self.client, self.pins, self.key, self.keeper)

    def test_ready_is_read_only(self):
        self.assertEqual(self.plan()["status"], "review")
        self.client.delete.assert_not_called()
        self.assertTrue(self.video.exists())

    def test_missing_receipt(self):
        folder.inspect_cached_receipt.side_effect = ValueError("no pass")
        with patch.object(folder, "compare", side_effect=AssertionError):
            self.assertIn("no pass", self.plan()["holds"])

    def test_busy(self):
        folder.consumers.return_value = ["busy"]
        self.assertIn("busy", self.plan()["holds"])
        folder.consumers.assert_called_once_with(
            [folder.WESTERN_DOWNLOAD_ALIAS / self.source.name, self.source, self.keeper],
            exclude_hash=self.key)

    def test_hold_and_missing_english(self):
        self.receipt["english_subtitle_streams"] = []
        with patch.object(folder, "review_holds", return_value={self.key: "preserve"}):
            self.assertEqual(len(self.plan()["holds"]), 2)

    def test_identity_change(self):
        with patch.object(folder, "compare", side_effect=lambda *_: self.video.write_bytes(b"changed")):
            with self.assertRaises(ValueError):
                self.plan()

    def test_extra_member(self):
        (self.source / "extra").touch()
        with self.assertRaises(ValueError):
            self.plan()

    def test_wrong_bytes(self):
        self.video.write_bytes(b"fake")
        with self.assertRaises(ValueError):
            self.plan()

    def test_manifest_drift(self):
        self.client.files.return_value[0]["priority"] = 0
        with self.assertRaises(ValueError):
            self.plan()

    def test_wrong_alias(self):
        folder.WESTERN_DOWNLOAD_ALIAS.unlink()
        with self.assertRaises(ValueError):
            self.plan()


if __name__ == "__main__":
    unittest.main()

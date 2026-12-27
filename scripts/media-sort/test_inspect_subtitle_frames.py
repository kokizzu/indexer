import os
from pathlib import Path
import unittest
from unittest.mock import patch

import inspect_subtitle_frames as frames


class FrameTests(unittest.TestCase):
    def test_receipt_required(self):
        with patch.object(frames, "cached_probe", return_value=None), patch.object(
                frames, "inspect_content_receipt", return_value={"receipt_status": "no_receipt"}
        ), patch.object(frames, "frame") as frame:
            with self.assertRaises(ValueError):
                frames.inspect(Path(__file__), Path(__file__), (0.2,))
            frame.assert_not_called()

    def test_reuse_content_receipt_after_inode_change(self):
        hit = dict(receipt_status="reusable_by_content_hash", duration="90")
        with patch.object(frames, "cached_probe", return_value=None), patch.object(
                frames, "inspect_content_receipt", return_value=hit
        ), patch.object(frames, "frame", return_value="jpeg"):
            result = frames.inspect(Path(__file__), Path(__file__), [0.25])
        self.assertEqual(result["frames"][0]["seconds"], 22.5)

    def test_bounded_positions(self):
        for bad in ([], [0.5] * 7, [-1], [1.1], [float("nan")], [0.1, 0.1]):
            with self.assertRaises(ValueError):
                frames.positions(60, bad)
        self.assertEqual(frames.positions(30, [0.2, 0.5]), [6, 15])

    def test_receipt_timing_and_open_descriptor(self):
        probe = dict(format=dict(duration="30.0"))
        def sample(fd, seconds):
            self.assertEqual(os.fstat(fd).st_ino, Path(__file__).stat().st_ino)
            self.assertEqual(seconds, 12)
            return "jpeg"
        with patch.object(frames, "cached_probe", return_value=probe), patch.object(frames, "frame", sample):
            result = frames.inspect(Path(__file__), Path(__file__), [0.4])
        self.assertEqual(result["frames"], [{"seconds": 12, "jpeg": "jpeg"}])


if __name__ == "__main__":
    unittest.main()

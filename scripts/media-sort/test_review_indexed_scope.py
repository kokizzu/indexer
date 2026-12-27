import unittest
from pathlib import Path
from unittest.mock import patch

import review_indexed_scope as review


class FollowUpTest(unittest.TestCase):
    def test_gap_is_not_an_episode_count_or_download_authorization(self):
        files = [Path(f"Example.S02E{ep:02}.mkv") for ep in (2, 2, 4)]
        state, detail = review.episodes("Example S02 [2-2,4of5Ew0]", files)
        self.assertEqual(state, "review")
        self.assertIn("1,3,5", detail)
        self.assertEqual(review.episodes("Example S01 [4Ew0]", files)[0], "review")
        self.assertEqual(review.episodes("Example S02 [4of_w0]", files)[0], "review")
        self.assertEqual(review.episodes("Example S02 [4Ew0]", [Path("Example.S02E01-04.mkv")])[0], "review")

    def test_exact_receipt_skips_probe(self):
        metadata = {"streams": [{"codec_type": "subtitle", "tags": {"language": "eng"}}]}
        with patch.object(review, "cached_probe", return_value=metadata), patch.object(review.subprocess, "run") as probe:
            self.assertEqual(review.subtitles(Path("/scope"), [Path(__file__)])[0], "completed")
            probe.assert_not_called()

    def test_signs_are_not_dialogue(self):
        files = [Path("Example.mkv")]
        with patch.object(review, "tracks", return_value=[{"forced": False, "title": "Signs & Songs"}]):
            self.assertEqual(review.subtitles(Path("/scope"), files)[0], "review")
        with patch.object(review, "tracks", return_value=[{"forced": False, "title": "Full English"}]):
            self.assertEqual(review.subtitles(Path("/scope"), files)[0], "completed")

    def test_standard_release_suffix_and_unknown_total(self):
        files = [Path("Example.S01E01.1080p.mkv")]
        self.assertEqual(review.episodes("Example S01 [1Ew0]", files)[0], "completed")
        self.assertEqual(review.episodes("Example S01 [1of_w0]", files)[0], "review")


if __name__ == "__main__":
    unittest.main()

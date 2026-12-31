import unittest
from unittest.mock import patch

import worker_version as version


class VersionTest(unittest.TestCase):
    def test_inspect_live_executable_not_installed_file(self):
        revision = "a" * 40
        metadata = f"\tpath\tindexer\n\tbuild\tvcs.revision={revision}\n\tbuild\tvcs.modified=true"
        with patch.object(version, "command", side_effect=[
            "42", metadata, "1 T indexer/mediaops.(*Store).IntegrityPriorities", "42"
        ]) as run:
            result = version.inspect()
            self.assertEqual(result["revision"], revision)
            self.assertTrue(result["modified"])
            self.assertTrue(result["priorityReaderLinked"])
            self.assertEqual(run.call_args_list[1].args[-1], "/proc/42/exe")
            self.assertEqual(run.call_args_list[2].args[-1], "/proc/42/exe")

    def test_unknown_metadata_and_old_worker(self):
        with patch.object(version, "command", side_effect=[
            "42", "\tpath\tindexer", "1 T indexer/mediaops.(*Store).ClaimIntegrityItem", "42"
        ]):
            result = version.inspect()
            self.assertIsNone(result["revision"])
            self.assertIsNone(result["modified"])
            self.assertFalse(result["priorityReaderLinked"])

    def test_reject_stopped_or_restarted_service(self):
        for values in (["0"], ["42", "\tpath\tindexer", "", "43"]):
            with patch.object(version, "command", side_effect=values), self.assertRaises(ValueError):
                version.inspect()


if __name__ == "__main__":
    unittest.main()

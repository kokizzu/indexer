import json
import unittest
from unittest.mock import Mock, patch

import batch_evidence as evidence


class BatchEvidenceTest(unittest.TestCase):
    def test_inode_drift_reuses_only_matching_bytes(self):
        before = [["a", 1, 2, 12], ["b", 1, 3, 10]]
        previous = {"identity": [["a", 1, 9, 12], ["b", 1, 8, 10]], "sha256": ["x", "y"]}
        with patch.object(evidence, "identity", side_effect=before * 3), \
                patch.object(evidence.gate, "content_hash", side_effect=["x", "y", "z", "y"]), \
                patch.object(evidence.gate, "inspect_content_receipt", side_effect=ValueError("fresh check")):
            result = evidence.evidence("a", "b", Mock(), [12, 10], previous)
            self.assertEqual(result["identity"], before)
            with self.assertRaisesRegex(ValueError, "fresh check"):
                evidence.evidence("a", "b", Mock(), [12, 10], previous)

    def test_review_binds_exact_plan_and_export(self):
        row = {"hash": "a"*40, "batch_members": "[]"}
        proof = {"1": {"identity": [["source"], ["keeper"]]}}
        stamp = evidence.review_stamp(row, proof, b"de")
        self.assertNotEqual(stamp, evidence.review_stamp(dict(row, batch_members="[1]"), proof, b"de"))
        self.assertNotEqual(stamp, evidence.review_stamp(row, {}, b"de"))
        self.assertNotEqual(stamp, evidence.review_stamp(row, proof, b"d1:xe"))

    def test_apply_requires_matching_keeper_and_live_claim_check(self):
        row = {"hash": "a"*40, "batch_members": json.dumps([
            dict(name="one.mkv", size=12, episode=1, source="/stage/one.mkv")])}
        proof = {"1": {"sha256": ["a", "b"]}}
        stamp = evidence.review_stamp(row, proof, b"de")
        receipt = dict(episode=1, path="/keep/one.mkv", sha256="b")
        pins = Mock()
        with patch.object(evidence.sorter, "read_state_payload",
                          side_effect=[json.dumps(proof), b"de"] * 3), \
                patch.object(evidence, "check_owners") as owners, \
                patch.object(evidence, "recheck_pairs") as check:
            evidence.require_review(None, row, [receipt], stamp, pins)
            check.assert_called_once()
            pins.recheck.assert_called_once()
            with self.assertRaisesRegex(ValueError, "keeper hash"):
                evidence.require_review(None, row, [dict(receipt, sha256="c")], stamp, pins)
            owners.side_effect = ValueError("claimed")
            with self.assertRaisesRegex(ValueError, "claimed"):
                evidence.require_review(None, row, [receipt], stamp, pins)
            check.assert_called_once()

    def test_changed_pair_blocks_export(self):
        pins = Mock()
        proof = {"1": {"identity": [["source"], ["keeper"]]}}
        args = ([{"episode": 1}], ["source"], ["keeper"], pins, proof)
        with patch.object(evidence, "identity", side_effect=[["source"], ["keeper"]]):
            evidence.recheck_pairs(*args)
        with patch.object(evidence, "identity", side_effect=[["source"], ["replaced"]]):
            with self.assertRaisesRegex(ValueError, "changed"):
                evidence.recheck_pairs(*args)

    def test_exact_flat_manifest(self):
        rows = [{"name": f"[Judas] Uchi no Otouto - S01E{n:02}.mkv", "size": 120,
                 "index": n - 1, "priority": 1, "progress": 1} for n in (1, 2)]
        expected = {row["name"]: row["size"] for row in rows}
        self.assertEqual(evidence.manifest(rows, expected), [0, 1])
        for change in ({"priority": 0}, {"progress": 0.5}, {"size": 0}, {"name": "../other"}, {"index": 1}):
            with self.assertRaises(ValueError):
                evidence.manifest([dict(rows[0], **change), rows[1]], expected)
        with self.assertRaises(ValueError):
            evidence.manifest(rows + [dict(rows[0], name="extra.txt", index=2)], expected)

    def test_scene_checks(self):
        frame = bytes(range(256)) * 9
        with patch.object(evidence, "frame", return_value=frame) as read:
            self.assertEqual(len(evidence.compare("a", "b", 1430, 1431)), 4)
            self.assertEqual(read.call_count, 8)
            with self.assertRaises(ValueError):
                evidence.compare("a", "b", 1430, 1433)
        with patch.object(evidence, "frame", return_value=bytes(2304)):
            with self.assertRaises(ValueError):
                evidence.compare("a", "b", 1430, 1430)
        with patch.object(evidence, "frame", side_effect=[frame, frame] * 3 + [frame, frame[::-1]]):
            with self.assertRaises(ValueError):
                evidence.compare("a", "b", 1430, 1430)


if __name__ == "__main__":
    unittest.main()

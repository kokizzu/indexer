import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from detach_replaced import detach, validate_pair


class ReplacedTests(unittest.TestCase):
    def test_retirement_is_exact_and_requires_idle_files(self):
        from detach_replaced import retire
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp, patch("detach_replaced.consumers", return_value=[]) as owners:
            paths = [Path(tmp) / name for name in ("bad.mkv", "good.avi", "good.eng.srt")]
            for path in paths:
                path.write_bytes(b"fixture")
            check = Mock()
            token = retire(paths, paths[0], {"files": list(map(str, paths))}, check)
            with self.assertRaises(ValueError):
                retire(paths, paths[0], {"changed": True}, check, token)
            owners.return_value = ["outstanding claim"]
            with self.assertRaises(ValueError):
                retire(paths, paths[0], {"files": list(map(str, paths))}, check, token)
            owners.return_value = []
            with paths[0].open("rb"), self.assertRaises(ValueError):
                retire(paths, paths[0], {"files": list(map(str, paths))}, check, token)
            self.assertTrue(all(path.exists() for path in paths))
            retire(paths, paths[0], {"files": list(map(str, paths))}, check, token)
            self.assertEqual([path.exists() for path in paths], [False, True, True])

    def test_only_same_episode_with_audio_failure_and_aligned_pass(self):
        source = Path("/stage/Series.S08E12.720p.mkv")
        keeper = Path("/stage/Series.S08E12.XviD.avi")
        timing = dict(sampled_alignment=True, keeper_delay_ms=40)
        receipt = dict(full_decode="pass")
        failure = dict(diagnostics=[dict(stderr_preview="[eac3 @ 0x123] error decoding the audio block")])
        validate_pair(source, keeper, timing, receipt, failure)
        for args in [
            (source, Path("/stage/Series.S08E13.avi"), timing, receipt, failure),
            (source, Path("/other/Series.S08E12.avi"), timing, receipt, failure),
            (source, keeper, dict(timing, keeper_delay_ms=80), receipt, failure),
            (source, keeper, dict(timing, sampled_alignment=False), receipt, failure),
            (source, keeper, timing, dict(full_decode="unknown"), failure),
            (source, keeper, timing, receipt, dict(diagnostics=[])),
        ]:
            with self.assertRaises(ValueError):
                validate_pair(*args)

    def test_changed_plan_or_manifest_never_detaches(self):
        client = Mock()
        path = Path("/stage/Series.S08E12.720p.mkv")
        digest = "a" * 40
        client.info.return_value = [dict(hash=digest, content_path=str(path), save_path="/stage",
                                         progress=1, state="stalledUP", amount_left=0, size=10)]
        client.files.return_value = [dict(name=path.name, size=10, priority=1)]
        check = Mock()
        token = detach(client, digest, path, 10, {"proof": 1}, check)
        with self.assertRaises(ValueError):
            detach(client, digest, path, 10, {"proof": 2}, check, token)
        client.files.return_value.append(dict(name="other", size=1, priority=0))
        with self.assertRaises(ValueError):
            detach(client, digest, path, 10, {"proof": 1}, check, token)
        client.delete.assert_not_called()
        client.files.return_value.pop()
        client.info.side_effect = [client.info.return_value, []]
        detach(client, digest, path, 10, {"proof": 1}, check, token)
        client.delete.assert_called_once_with(digest, False)
        self.assertGreaterEqual(check.call_count, 2)


if __name__ == "__main__":
    unittest.main()

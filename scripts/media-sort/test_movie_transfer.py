import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import movie_transfer as transfer


class MovieTransfer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / 'staging/Film 2026 [w0]/Film.2026.mkv'
        self.dest = Path(tmp.name) / '_w2026' / self.source.parent.name / self.source.name
        self.source.parent.mkdir(parents=True)
        self.dest.parent.parent.mkdir()
        self.source.write_bytes(b'film')
        self.sha = hashlib.sha256(b'film').hexdigest()
        consumers = patch.object(transfer, 'consumers', return_value=[])
        self.busy = consumers.start()
        self.addCleanup(consumers.stop)

    def step(self, action, key=''):
        return transfer.transfer(self.source, self.dest, self.sha, action, key, lambda: None)

    def test_copy_then_retire(self):
        plan = self.step('plan')
        self.assertFalse(self.dest.exists())
        self.step('copy', plan)
        self.assertTrue(self.source.exists())
        with self.assertRaises(ValueError):
            self.step('retire', plan)
        self.step('retire', self.step('plan'))
        self.assertFalse(self.source.parent.exists())
        self.assertEqual(self.dest.read_bytes(), b'film')

    def test_changed_source_with_old_receipt(self):
        self.step('copy', self.step('plan'))
        self.source.write_bytes(b'edit')
        with self.assertRaises(ValueError):
            self.step('retire', self.step('plan'))
        self.assertEqual(self.source.read_bytes(), b'edit')

    def test_corrupt_copy(self):
        self.step('copy', self.step('plan'))
        self.dest.write_bytes(b'bad!')
        with self.assertRaises(ValueError):
            self.step('retire', self.step('plan'))
        self.assertTrue(self.source.exists())

    def test_busy_or_extra(self):
        plan = self.step('plan')
        self.busy.return_value = ['qB']
        with self.assertRaises(ValueError):
            self.step('copy', plan)
        self.busy.return_value = []
        self.source.with_suffix('.srt').touch()
        with self.assertRaises(ValueError):
            self.step('copy', plan)

    def test_collision(self):
        plan = self.step('plan')
        self.dest.parent.mkdir()
        self.dest.symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.step('copy', plan)
        self.assertTrue(self.source.exists())


if __name__ == '__main__':
    unittest.main()

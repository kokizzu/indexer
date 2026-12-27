import sqlite3
import tempfile
import unittest
from pathlib import Path

from western_merge_plan import managed_paths, plan


class WesternPlanTest(unittest.TestCase):
    def test_indexer_claims_include_alias_and_destination_not_sibling(self):
        from western_merge_plan import annotate_indexer
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE media_ops_runs(id, status)')
            db.execute('CREATE TABLE media_ops_items(run_id, state, source_path, destination_path)')
            db.execute("INSERT INTO media_ops_runs VALUES (1,'running'),(2,'completed')")
            db.executemany('INSERT INTO media_ops_items VALUES (?,?,?,?)', [
                (1, 'pending', '/old/S/e', '/new/S/e'),
                (1, 'running', '/alias/S/e', ''),
                (1, 'pending', None, '/new/S/f'),
                (1, 'pending', '/old/S2/e', ''),
                (1, 'completed', '/old/S/z', ''),
                (2, 'pending', '/old/S/b', ''),
            ])
            rows = [dict(source='/old/S', destination='/new/S', aliases=['/alias/S'])]
            annotate_indexer(rows, db)
            self.assertEqual(rows[0]['indexer'], {'pending': 2, 'running': 1})
            self.assertTrue(rows[0]['managed'])

    def test_shared_save_root_does_not_reserve_unrelated_seasons(self):
        root = Path('/library/_ws2sort')

        class Client:
            def info(self):
                return [{'hash': 'one', 'save_path': str(root),
                         'content_path': '/download-temp/Leonardo'}]

            def files(self, digest):
                return [{'name': 'Leonardo/01.mkv'}]

        self.assertEqual(managed_paths(Client(), [root]), {root/'Leonardo/01.mkv'})
        client = Client()
        client.files = lambda _: []
        self.assertEqual(managed_paths(client, [root]), {root})

    def test_same_lane_alias_overlap_and_blocking_collisions(self):
        with tempfile.TemporaryDirectory() as base:
            old, new = Path(base)/'old', Path(base)/'new'
            for root in (old, new):
                for lane in ('_ws', '_ws2sort'):
                    (root/lane).mkdir(parents=True)
            a = old/'_ws'/'Silo S01 2023 [10Ew0]'
            b = old/'_ws2sort'/'Silo S03 [10-10of_w0]'
            for src in (a,b):
                src.mkdir()
                (src/'ep.mkv').write_bytes(b'x')
            dest = new/'_ws'/a.name
            dest.mkdir()
            (dest/'ep.mkv').mkdir()
            (dest/'extra').write_bytes(b'x')
            (a/'extra').write_bytes(b'y')
            (a/'extra-dir').mkdir()
            (dest/'extra-dir').touch()
            alias = new/'_ws'/'Silo.2026.S03.1080p'
            alias.mkdir()
            rows = {r['source']:r for r in plan(old,new,[alias/'ep10.mkv'])}
            self.assertEqual(rows[str(b)]['destination'], str(new/'_ws2sort'/b.name))
            self.assertEqual(rows[str(b)]['aliases'], [str(alias)])
            self.assertTrue(rows[str(b)]['managed'])
            self.assertEqual(rows[str(a)]['aliases'], [])
            self.assertEqual({r['conflict'] for r in rows[str(a)]['entries']},
                             {'directory/directory','file/file','file/directory','directory/file'})
            self.assertTrue((a/'extra').exists())
            self.assertFalse((new/'_ws2sort'/b.name).exists())


if __name__ == '__main__':
    unittest.main()

import sqlite3
import tempfile
import unittest
from pathlib import Path

from western_merge_plan import managed_paths, plan


class WesternPlanTest(unittest.TestCase):
    def test_qbt_evidence_preserves_multiple_owners_without_including_indexer_claims(self):
        from western_merge_plan import STAGING as root, WESTERN_DOWNLOAD_ALIAS as alias, attach_qbt_owners
        leaf = 'Silo.S03E10.mkv'

        class Client:
            def info(self):
                return [dict(hash=h, save_path=str(alias), content_path=str(alias/leaf),
                             magnet_uri='not-for-report') for h in ('b', 'a')]

            def files(self, digest):
                return [dict(name=leaf, size=100, priority=int(digest == 'a'))]

        client = Client()
        claims = {}
        paths = managed_paths(client, [root], claims)
        self.assertEqual(paths, {root / leaf})
        rows = [dict(managed=[str(root / leaf)]), dict(managed=['/unrelated'])]
        attach_qbt_owners(rows, client, claims)
        self.assertEqual(rows[1]['qbt_owners'], [])
        owners = rows[0]['qbt_owners']
        self.assertEqual([o['hash'] for o in owners], ['a', 'b'])
        for o in owners:
            self.assertEqual(o['paths'], [str(root / leaf)])
            self.assertEqual(o['save_path'], str(alias))
            self.assertEqual(o['content_path'], str(alias / leaf))
            self.assertNotIn('magnet_uri', o)
            self.assertEqual(o['members'], client.files(o['hash']))

    def test_downloads_alias_reserves_only_matching_western_paths(self):
        from western_merge_plan import annotate_indexer
        root = Path('/media/kyz/sshhlashtor/_ws2sort')
        alias = Path('/media/kyz/Sea8TBG/Downloads/_ws2sort')
        leaf = 'Silo.S03E10.Troy.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv'

        class Client:
            def info(self):
                return [dict(hash='a', save_path=str(alias), content_path=str(alias/leaf)),
                        dict(hash='b', save_path=str(alias/'Other'), content_path='/temp/Other')]

            def files(self, digest):
                return [dict(name=leaf)]

        self.assertEqual(managed_paths(Client(), [root]), {root/leaf, root/'Other'})
        rows = [dict(source='/old/Silo', destination=str(root/'Silo'), aliases=[str(root/leaf)]),
                dict(source='/old/Silo2', destination=str(root/'Silo2'), aliases=[])]
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE media_ops_runs(id, status)')
            db.execute('CREATE TABLE media_ops_items(run_id, state, source_path, destination_path)')
            db.execute("INSERT INTO media_ops_runs VALUES (1,'running')")
            db.execute("INSERT INTO media_ops_items VALUES (1,'pending',?,?)",
                       (str(alias/leaf), str(root/leaf)))
            annotate_indexer(rows, db)
        self.assertEqual(rows[0]['claims_by_role'], {'alias': {'pending': 1}})
        self.assertIn(str(alias/leaf), rows[0]['managed'])
        self.assertFalse(rows[1]['managed'])

    def test_alias_collisions_preserve_claims_and_never_follow_links(self):
        with tempfile.TemporaryDirectory() as base:
            old, new = Path(base)/'old', Path(base)/'new'
            for root in (old, new):
                for lane in ('_ws', '_ws2sort'):
                    (root/lane).mkdir(parents=True)
            src = old/'_ws'/'Atlanta S01 2016 [10Ew0]'
            dst = new/'_ws'/'Atlanta S01 [10Ew0]=next2watch'
            for root in (src, dst):
                root.mkdir()
                (root/'01.mkv').write_bytes(b'video')
            (src/'02.mkv').touch()
            (dst/'02.mkv').mkdir()
            for folder in ('Extras', 'Link'):
                (src/folder).mkdir()
                (src/folder/'01.mkv').touch()
            (dst/'Extras').touch()
            (dst/'Link').symlink_to(dst, target_is_directory=True)
            (src/'03.mkv').touch()
            row = next(plan(old, new, [dst/'01.mkv']))
            self.assertEqual(row['managed'], [str(dst/'01.mkv')])
            self.assertFalse(any(e['conflict'] for e in row['entries']))
            conflicts = row['alias_conflicts']
            pair = next(c for c in conflicts if c['conflict'] == 'file/file')
            self.assertEqual((pair['source_size'], pair['destination_size']), (5, 5))
            (dst/'01.mkv').write_bytes(b'other cut')
            changed = next(plan(old, new, []))['alias_conflicts']
            pair = next(c for c in changed if c['conflict'] == 'file/file')
            self.assertEqual((pair['source_size'], pair['destination_size']), (5, 9))
            self.assertEqual({c['destination']: c['conflict'] for c in conflicts}, {
                str(dst/'01.mkv'): 'file/file', str(dst/'02.mkv'): 'file/directory',
                str(dst/'Extras'): 'directory/file', str(dst/'Link'): 'directory/special',
                str(dst/'Extras/01.mkv'): 'blocked-parent', str(dst/'Link/01.mkv'): 'blocked-parent',
            })
            for c in conflicts:
                self.assertEqual(Path(c['source']).relative_to(src), Path(c['destination']).relative_to(dst))

    def test_single_gap_preview_preserves_claim_and_rejects_ambiguous_targets(self):
        with tempfile.TemporaryDirectory() as base:
            old, new = Path(base)/'old', Path(base)/'new'
            for root in (old, new):
                for lane in ('_ws', '_ws2sort'):
                    (root/lane).mkdir(parents=True)
            src = old/'_ws2sort'/'60 Minutes S58 [49-49of_w0]'
            dst = new/'_ws2sort'/'60 Minutes S58 [47-48of_w0]'
            src.mkdir()
            dst.mkdir()
            episode = '60.Minutes.S58E49.720p.mkv'
            (src/episode).write_bytes(b'x')
            for n in (47, 48):
                (dst/f'60.Minutes.S58E{n}.mkv').write_bytes(b'y')

            def read():
                return next(plan(old, new, [dst/'60.Minutes.S58E47.mkv']))

            row = read()
            target = dst.with_name('60 Minutes S58 [47-49of_w0]')
            self.assertTrue(row['managed'])
            self.assertEqual(row['merge_preview'], dict(existing=str(dst), renamed=str(target),
                                                       source=str(src/episode), destination=str(target/episode)))
            self.assertFalse(target.exists())
            for conflict in ('60.Minutes.S58E49.other.mkv', 'Other.S58E46.mkv',
                             '60.Minutes.S58E46-E47.mkv', '60.Minutes.S59E50.mkv'):
                (dst/conflict).write_bytes(b'x')
                self.assertNotIn('merge_preview', read())
                (dst/conflict).unlink()
            extra = dst.parent/'60.Minutes.S58E47.720p'
            extra.mkdir()
            self.assertNotIn('merge_preview', read())
            extra.rmdir()
            target.mkdir()
            self.assertNotIn('merge_preview', read())

    def test_staging_alias_with_release_extras_only(self):
        from western_transfer import release_extras
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)/'Rooster.S01E06.Cop.Hawk.720p.HEVC.x265-MeGusta'
            screens = folder/'Screens'
            screens.mkdir(parents=True)
            (folder/(folder.name + '.nfo')).write_text('notes')
            (folder/'Torrent Downloaded From     UIndex.org      .txt').write_text('source')
            (screens/'screen0001.jpg').write_bytes(b'jpeg')
            self.assertTrue(release_extras(folder))
            for extra in ('episode.mkv', 'English.srt', 'Screens/secret.mp4', 'unknown.txt'):
                with self.subTest(extra=extra):
                    (folder/extra).write_text('keep')
                    self.assertFalse(release_extras(folder))
                    (folder/extra).unlink()
            (screens/'screen0002.jpg').symlink_to('screen0001.jpg')
            with self.assertRaises(ValueError):
                release_extras(folder)

    def test_transfer_review_and_byte_comparison(self):
        from western_transfer import transfer
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp)/'source', Path(temp)/'destination'
            src.mkdir()
            (src/'ep.mkv').write_bytes(b'video')
            guard = lambda: None
            key = transfer(src, dst, 'plan', '', guard)['review']
            with self.assertRaises(ValueError):
                transfer(src, dst, 'copy', 'stale', guard)
            self.assertFalse(dst.exists())
            def busy():
                raise ValueError('busy')

            with self.assertRaisesRegex(ValueError, 'busy'):
                transfer(src, dst, 'copy', key, guard, busy)
            self.assertFalse(dst.exists())
            result = transfer(src, dst, 'copy', key, guard)
            self.assertTrue(src.exists())
            self.assertEqual(result['action'], 'retire')
            (dst/'ep.mkv').write_bytes(b'wrong')
            bad = transfer(src, dst, 'plan', '', guard)
            with self.assertRaisesRegex(ValueError, 'byte mismatch'):
                transfer(src, dst, 'retire', bad['review'], guard)
            self.assertTrue(src.exists())
            (dst/'ep.mkv').write_bytes(b'video')
            ready = transfer(src, dst, 'plan', '', guard)
            transfer(src, dst, 'retire', ready['review'], guard)
            self.assertFalse(src.exists())
            self.assertEqual((dst/'ep.mkv').read_bytes(), b'video')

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
            rows.append(dict(source='/other/S', destination='/other-new/S', aliases=['/alias/S'],
                             managed=['/other-new/S/file.mkv']))
            annotate_indexer(rows, db)
            self.assertEqual(rows[0]['indexer'], {'pending': 2, 'running': 1})
            self.assertEqual(rows[0]['claims_by_role'], {
                'source': {'pending': 1}, 'destination': {'pending': 2}, 'alias': {'running': 1}})
            self.assertEqual(rows[1]['claims_by_role'], {
                'alias': {'running': 1}, 'destination': {'qbt': 1}})
            self.assertEqual(rows[1]['managed'], ['/alias/S/e', '/other-new/S/file.mkv'])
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

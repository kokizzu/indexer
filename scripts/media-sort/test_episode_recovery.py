"""Regression cases for exact episode selection from saved qB searches."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import episode_recovery as recovery
from episode_recovery import select


def release(name, digest="a", seeds=5, size=200):
    return dict(fileName=name, fileUrl="magnet:?xt=urn:btih:" + digest * 40,
                nbSeeders=seeds, fileSize=size)


class RecoveryTest(unittest.TestCase):
    def test_dated_repair_is_recognized_after_transfer(self):
        aliases, ranges, totals = recovery.review.season_identity("Urzila", 1)
        name = "Urzila (2026) - S01E01 - HDTV-720p - bigilli.mp4"
        self.assertEqual(totals, {6})
        self.assertEqual(recovery.episode(name, 1, aliases, ranges), 1)
        self.assertIsNone(recovery.episode(name.replace("2026", "2025"), 1, aliases, ranges))

    def test_failed_single_repair_preserves_complete_season(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
                recovery.review.gate, "cached_failure_for_identity", return_value={"exit_code": 69}) as failed, \
                patch.object(recovery.review.gate, "cached_digest_for_identity", return_value=None) as passed, \
                patch.object(recovery.review, "live_queue", return_value=[]) as queue:
            folder = Path(root)
            files = []
            for n in range(1, 7):
                (folder / f"Urzila.S01E{n:02}.mkv").write_bytes(b"damaged")
                files.append(dict(path=f"Urzila 2026 - S01/Urzila (2026) - S01E{n:02} - HDTV-720p.mp4", length=20))
            def plan():
                return recovery.repair_selection(folder, "Urzila.S01E01.mkv", "Urzila", 1, 1, files)
            self.assertEqual(plan(), [1, 0, 0, 0, 0, 0])
            passed.return_value = "pass"
            with self.assertRaises(ValueError):
                plan()
            passed.return_value = None
            failed.return_value = None
            with patch.object(recovery.review.gate, "inspect_content_receipt",
                              return_value={"receipt_status": "reusable_by_content_hash"}):
                with self.assertRaises(ValueError):
                    plan()
            failed.return_value = {"exit_code": 69}
            queue.return_value = [dict(name="Urzila S01E01")]
            with self.assertRaises(ValueError):
                plan()
            queue.return_value = []
            files[-1] = files[0]
            with self.assertRaises(ValueError):
                plan()

    def test_resume_only_reviewed_missing_single(self):
        with tempfile.TemporaryDirectory() as root, patch.object(recovery, "preflight"), \
                patch.object(recovery.review, "review") as check, patch.object(
                    recovery.sorter, "QBT_TEMP_ROOT", Path(root) / "temp"):
            from unittest.mock import Mock
            scope = Path(root) / "Traffic Cops S13 [31-31,33of_w0]"
            scope.mkdir()
            recovery.sorter.QBT_TEMP_ROOT.mkdir()
            pins = Mock()
            pins.resolve.side_effect = lambda p: p
            client = Mock()
            digest = "a" * 40
            name = "Traffic Cops S13E32 1080p HDTV H264-DARKFLiX"
            filename = name.replace(" ", ".") + ".mkv"
            owner = dict(hash=digest, name=name, state="stoppedDL", progress=0, size=200,
                         save_path=str(scope), content_path=str(recovery.sorter.QBT_TEMP_ROOT / filename))
            client.files.return_value = [dict(name=filename, size=200, priority=1, progress=0)]
            client.info.return_value = [owner]
            def gap(*args, **kwargs):
                kwargs["on_existing_gap"](13, {"trafficcops"}, [], {32})
                return "review", "gap"
            check.side_effect = gap
            def resume(token=None):
                return recovery.resume_single(client, scope, digest, pins, token)
            token = resume()["selection"]
            client.info.return_value = [owner, dict(owner, hash="b" * 40)]
            with self.assertRaises(ValueError):
                resume(token)
            client.info.return_value = [owner]
            with self.assertRaises(ValueError):
                resume("stale")
            with patch.dict(owner, save_path=str(scope.parent)):
                with self.assertRaises(ValueError):
                    resume(token)
            check.side_effect = None
            check.return_value = ("completed", "already here")
            with self.assertRaises(ValueError):
                resume(token)
            client.request.assert_not_called()
            check.side_effect = gap
            client.info.side_effect = [[owner], [owner], [owner], [dict(owner, state="stalledDL")]]
            with patch.object(recovery.time, "sleep"):
                self.assertEqual(resume(token)["state"], "stalledDL")
            client.request.assert_called_once_with("POST", "/api/v2/torrents/start", {"hashes": digest})

    def test_maxton_staging_aliases_veto_peer_episodes(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
                recovery.sorter, "ws_root_for", return_value=Path(root)), patch.object(
                recovery, "PinnedPaths") as guard, patch.object(
                recovery.review, "PinnedPaths") as reader, patch.object(
                recovery.sorter, "manual_alias_rows", return_value=[]), patch.object(
                recovery.review, "live_queue", return_value=[]), patch.object(
                recovery.search, "STATE_DIR", Path(root)):
            for pin in (guard, reader):
                pin.return_value.__enter__.return_value.resolve.side_effect = lambda p: p
            scope = Path(root) / "Maxton Hall The World Between Us S02 [5-6of_w0]"
            peer = Path(root) / "Maxton Hall Die Welt zwischen uns S02 [4-4of_w0]"
            for folder, episodes in ((scope, [5, 6]), (peer, [4])):
                folder.mkdir()
                for n in episodes:
                    name = folder.name.split(" S02")[0].replace(" ", ".")
                    (folder / f"{name}.S02E{n:02}.720p.mkv").write_bytes(b"video")
            rows = [release(f"Maxton Hall Die Welt zwischen uns S02E{n:02} ENG", str(n)) for n in (1, 4)]
            (Path(root) / "1.json").write_text(json.dumps({"results": rows}))
            folders = [scope, peer]

            def children(parent):
                return [dict(path=str(p), is_dir=1) for p in folders if p.parent == parent]

            with patch.object(recovery.sorter, "load_library_index", return_value=True), \
                    patch.object(recovery.sorter, "indexed_children", side_effect=children), \
                    patch.dict(recovery.os.environ, MEDIA_RECOVERY_PEER=str(peer)):
                excluded = recovery.recover(scope, 1, 4)
                self.assertNotIn("selection", excluded)
                self.assertIn("Unqueued: 1,2,3;", excluded["reason"])
                with patch.dict(recovery.os.environ, MEDIA_REVIEW_SCOPE=str(scope)), \
                        patch.object(recovery, "saved_results", side_effect=AssertionError):
                    coverage = recovery.main("coverage")
                    self.assertEqual(coverage["reason"], excluded["reason"])
                    self.assertNotIn("selection", coverage)
                with patch.dict(recovery.os.environ, MEDIA_BATCH_INDEX="0", MEDIA_BATCH_EPISODES="1,4"):
                    with self.assertRaisesRegex(ValueError, "current gaps"):
                        recovery.recover(scope, 1, 1)
                self.assertIn("selection", recovery.recover(scope, 1, 1))
                folders.append(Path(root) / "Maxton Hall The World Between Us S02 [1of_w0]")
                self.assertNotIn("selection", recovery.recover(scope, 1, 1))
                folders.pop()
                for n in (1, 2, 3):
                    path = peer / f"Maxton.Hall.Die.Welt.zwischen.uns.S02E{n:02}.mkv"
                    path.write_bytes(b"video")
                self.assertIn("consolidate before promotion", recovery.recover(scope, None, None)["reason"])

    def test_nested_specials(self):
        root = "Example! [Dual Audio-EngSubs]"
        files = [dict(path=f"{root}/Season 1/Example S01E{i:02}.mkv", length=100)
                 for i in range(1, 13)]
        files += [dict(path=f"{root}/Extras/{name}.mkv", length=1)
                  for name in ("NCOP", "NCED 01", "NCED 02")]
        files += [dict(path=f"{root}/Specials/[Group] Example! - S00SP{i:02}.mkv", length=20)
                  for i in range(7)]
        priorities = recovery.special_priorities(files, "Example!", 6)
        self.assertEqual(priorities, [0]*16 + [1]*6)
        actual = [dict(name=f["path"], size=f["length"], priority=p)
                  for f, p in zip(files, priorities)]
        batch = dict(files=files, priorities=priorities)
        recovery.verify_batch_selection(batch, actual, nested=True)
        actual[0]["priority"] = 1
        with self.assertRaises(ValueError):
            recovery.verify_batch_selection(batch, actual, nested=True)
        for changed in (files[:-1], files + [files[-1]], files + [dict(files[-1], path="../bad.mkv")]):
            with self.assertRaises(ValueError):
                recovery.special_priorities(changed, "Example!", 6)

    def test_miraculous_s06_blocks_numeric_recovery(self):
        for title in ("Miraculous Tales of Ladybug and Cat Noir", "Miraculous Tales of Ladybug Cat Noir"):
            state, reason = recovery.review.episodes(
                title + " S06 [1-1,3of26Ew0]", [Path(title + " S06E03.mkv")], self.fail, on_gaps=self.fail)
            self.assertEqual(state, "review")
            self.assertIn("story title", reason)
            self.assertEqual(recovery.review.season_identity(title, 6)[2], {26})
            self.assertFalse(recovery.review.mixed_story_order({recovery.review.norm(title)}, 5))

    def test_audited_order_preserves_different_stories_with_same_number(self):
        old = "Show.S06E14.720p.mkv"
        audit = {"local": {old: [5, 2]}, "wanted": {"14": [1, "Noe"]}}
        batch = {"files": [{"path": "Season/Show.S06E14.Noe.1080p.mkv"}], "priorities": [1]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / old).write_bytes(b"video")
            def check():
                recovery.check_story_order(path, audit, 6, {"show"}, 2, batch)
            check()
            audit["wanted"]["14"][0] = 2
            with self.assertRaises(ValueError):
                check()
            audit["wanted"]["14"] = [1, "Different"]
            with self.assertRaises(ValueError):
                check()
            audit["wanted"]["14"] = [1, "Noe"]
            (path / old).write_bytes(b"changed")
            with self.assertRaises(ValueError):
                check()

    def test_manifest_inspection_never_submits_mixed_order_pack(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(recovery.search, "STATE_DIR", Path(tmp)), \
                patch.dict(recovery.os.environ, QBT_SEARCH_ID="42", MEDIA_BATCH_INDEX="0"), \
                patch.object(recovery.sorter, "QbtClient") as factory:
            client = factory.return_value
            client.info.return_value = []
            row = release("Miraculous S06 1080p")
            (Path(tmp) / "42.json").write_text(json.dumps({"results": [row]}))
            files = [{"path": "S06/06 - Climatiqueen.mkv", "length": 110},
                     {"path": "S06/22 - Lady Chaos.mkv", "length": 90}]
            def respond():
                client.request.return_value = json.dumps({"infohash_v1": "a"*40, "info": {"files": files}})
            respond()
            result = recovery.main("manifest")
            self.assertEqual(result["files"], files)
            self.assertNotIn("selection", result)
            client.request.assert_called_once_with("POST", "/api/v2/torrents/fetchMetadata",
                                                   {"source": row["fileUrl"]})
            client.request.return_value = json.dumps({"infohash_v1": "b"*40})
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                recovery.main("manifest")
            files[1]["path"] = "S06/setup.zip"
            respond()
            with self.assertRaisesRegex(ValueError, "non-video"):
                recovery.main("manifest")
            client.info.return_value = [{"hash": "a"*40}]
            with self.assertRaisesRegex(ValueError, "owned"):
                recovery.main("manifest")

    def test_lockdown_bilingual_singles_and_existing_owner(self):
        aliases = recovery.review.LOCKDOWN_TITLES
        prefix = "[FckDubs] Lockdown Zone: Level X ( Kankin Kuiki Level X ) - "
        tags = " [1080p h264][DDP2.0]"
        titles = ["Confinement", "Reunion", "Brainwashing", "Encounter", "Resistance", "Bright Future"]
        rows = [release(f"{prefix}{n:02} - {title}{tags}", str(n))
                for n, title in enumerate(titles, 1)]
        for n, row in enumerate(rows, 1):
            picked = select(rows, [], 1, n, aliases, [])
            self.assertIsNotNone(picked)
            self.assertEqual(picked["index"], n - 1)
            self.assertFalse(picked["english_marker"])
            owner = dict(name=row["fileName"] + ".mkv", hash="b" * 40, progress=1)
            self.assertIsNone(select(rows, [owner], 1, n, aliases, []))
        for name in (prefix + "Season 1" + tags, prefix + "01 - 06" + tags,
                     rows[0]["fileName"].replace("Kankin Kuiki", "Other")):
            self.assertIsNone(recovery.episode(name, 1, aliases, []))
        self.assertIsNone(recovery.episode(rows[0]["fileName"], 2, aliases, []))

    def test_airing_worker_preserves_unreviewed_leading_gap(self):
        title = "90 Day Fiancé: The Other Way S08 2026 [2-11,13of_w0]"
        files = [Path(f"90.Day.Fiance.The.Other.Way.S08E{n:02}.mkv")
                 for n in [*range(2, 12), 13]]

        def check(scope, lane, *, on_gaps):
            return recovery.review.episodes(title, files, lambda: [], on_gaps=on_gaps)

        output = io.StringIO()
        result = dict(queued=[dict(episode=12, hash="a"*40, state="downloading")],
                      unresolved=[], stalled=[], errors=[])
        with patch.dict(recovery.os.environ, {"MEDIA_REVIEW_SCOPE": "/library/" + title,
                                               "MEDIA_REVIEW_LANE": "episode-coverage"}, clear=True), \
                patch.object(recovery.review, "review", side_effect=check), \
                patch.object(recovery, "queue_cached_gaps", return_value=result) as submit, \
                redirect_stdout(output):
            recovery.run_followup()
        self.assertEqual(submit.call_args.args[-1], {12})
        report = json.loads(output.getvalue())
        self.assertEqual(report["state"], "review")
        self.assertIn("E01", report["reason"])
        self.assertIn("Queued E12", report["reason"])

    def test_followup_guard_failure_is_deferred(self):
        output = io.StringIO()
        job = {"Scope": "/unmounted/title", "Lane": "english-subtitles"}
        with patch.dict(recovery.os.environ, MEDIA_REVIEW_STDIN="1"), \
                patch("sys.stdin", io.StringIO(json.dumps(job))), \
                patch.object(recovery.review, "review", side_effect=RuntimeError("offline")), \
                redirect_stdout(output):
            recovery.run_followup()
        result = json.loads(output.getvalue())
        self.assertEqual(result["state"], "deferred")
        self.assertIn("mount", result["reason"])

    def test_archive_owner_needs_review_unless_episode_has_another_owner(self):
        name = "Smartypants S03E15 Change Your Expectations 1080p HEVC x265-MeGusta"
        archive = dict(name=name, hash="a" * 40, progress=1, content_path="/in/movie.ZIP")
        video = dict(name=name, hash="b" * 40, progress=1, content_path="/in/movie.mkv")

        def coverage(queue):
            return recovery.review.queue_coverage(queue, 3, {"smartypants"}, [], {15}, 0)

        self.assertEqual(coverage([archive])["state"], "queue-review")
        for queue in ([archive, video], [video, archive]):
            self.assertEqual(coverage(queue)["queued"], {15})

    def test_installer_sized_results_are_not_auto_selected(self):
        name = "Call The Midwife Sisters In Arms S01E01"
        rows = [release(name + " 720p HEVC x265-MeGusta", seeds=47, size=118557133)]
        args = ([], 1, 1, {"callthemidwifesistersinarms"}, [])
        self.assertIsNone(select(rows, *args))
        rows.append(release(name + " 480p x264-mSD", "b", size=353179383))
        self.assertEqual(select(rows, *args)["index"], 1)

    def test_welsh_and_shedar_aliases_share_gap_and_queue_coverage(self):
        aliases, ranges, totals = recovery.review.season_identity(
            "Aoki Denshou Welsh and Shedar, Welsh and Shedar", 1)
        self.assertEqual(totals, {12})
        rows = [release("Welsh and Shedar S01E08 1080p YT WEB-DL DUAL")]
        self.assertIsNotNone(select(rows, [], 1, 8, aliases, ranges))
        for title in ("Welsh & Shedar", "Aoki Denshou Welsh & Shedar"):
            owner = dict(name=f"[Group] {title} - S01E08 [720p]", hash="b" * 40)
            self.assertIsNone(select(rows, [owner], 1, 8, aliases, ranges))
        self.assertFalse(recovery.review.season_identity("Welsh and Shedar", 2)[2])

    def test_christmas_markets_dated_episode(self):
        aliases, ranges, totals = recovery.review.season_identity("Europe's Secret Christmas Markets", 1)
        self.assertEqual(totals, {2})
        name = "Europes Secret Christmas Markets 2026 S01E02 720p WEB H264-JFF"
        self.assertIsNotNone(select([release(name)], [], 1, 2, aliases, ranges))
        self.assertIsNone(select([release(name.replace("2026", "2025"))], [], 1, 2, aliases, ranges))
        owner = dict(name=name.replace("2026 ", ""), hash="b" * 40)
        self.assertIsNone(select([release(name)], [owner], 1, 2, aliases, ranges))

    def test_western_subset_checks_actual_episodes_and_year(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
                recovery.sorter, "ws_root_for", return_value=Path(root)), patch.object(recovery, "PinnedPaths") as pins:
            pins.resolve.side_effect = lambda p: p
            scope = Path(root) / "Judy Justice S04 2026 [-4,6-9,11-120of120Ew0]=check"
            peer = Path(root) / "Judy Justice S04 [83-85of_w0]"
            for folder in (scope, peer):
                folder.mkdir()
                for episode in (83, 84, 85):
                    ext = "avi" if folder == scope and episode == 85 else "mkv"
                    (folder / f"Judy.Justice.S04E{episode}.{ext}").write_bytes(b"video")
            (scope / "Judy.Justice.S04E120.mkv").write_bytes(b"video")
            evidence = recovery.duplicate_evidence(scope, peer, pins)
            self.assertEqual([row[0] for row in evidence[str(peer)]], [83, 84, 85])
            for other in (Path(str(peer).replace("S04 ", "S04 2025 ")), Path(str(peer) + "=unc")):
                peer.rename(other)
                with self.assertRaises(ValueError):
                    recovery.duplicate_evidence(scope, other, pins)
                other.rename(peer)
            (peer / "Judy.Justice.S04E05.mkv").write_bytes(b"video")
            with self.assertRaises(ValueError):
                recovery.duplicate_evidence(scope, peer, pins)

    def test_eastern_subset_requires_matching_identity_and_actual_coverage(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
                recovery.sorter, "EASTERN_STAGING", Path(root)), patch.object(recovery, "PinnedPaths") as pins:
            pins.resolve.side_effect = lambda p: p
            prefix = "100 Days of Deception S01 2026 KOREAN "
            scope = Path(root) / (prefix + "[12of16Ew0]=raw=check")
            peer = Path(root) / (prefix + "[-8,10-12of16Ew0]=raw=check")
            for folder in (scope, peer):
                folder.mkdir()
                (folder / "100.Days.of.Deception.S01E05.mkv").write_bytes(b"video")
            (scope / "100.Days.of.Deception.S01E06.mkv").write_bytes(b"video")
            evidence = recovery.duplicate_evidence(scope, peer, pins)
            self.assertEqual(len(evidence[str(peer)]), 1)
            for other in (scope, Path(str(peer).replace("2026", "2025")),
                          Path(str(peer).replace("KOREAN", "CHINESE")), Path(str(peer) + "=unc")):
                with self.assertRaises(ValueError):
                    recovery.duplicate_evidence(scope, other, pins)
            (peer / "100.Days.of.Deception.S01E13.mkv").write_bytes(b"video")
            with self.assertRaises(ValueError):
                recovery.duplicate_evidence(scope, peer, pins)

    def test_explicit_duplicate_peer_does_not_hide_unrelated_gap(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(recovery, "PinnedPaths") as guard, \
                patch.object(recovery.review, "PinnedPaths") as reader, \
                patch.object(recovery.sorter, "manual_alias_rows", return_value=[]), \
                patch.object(recovery.review, "live_queue", return_value=[]), \
                patch.object(recovery.search, "STATE_DIR", Path(root)), \
                patch.object(recovery.sorter, "ANIME_STAGING", Path(root)), \
                patch.object(recovery.sorter, "ws_root_for", return_value=Path(root) / "west"), \
                patch.object(recovery.sorter, "QbtClient") as client:
            for pin in (guard, reader):
                pin.return_value.__enter__.return_value.resolve.side_effect = lambda p: p
            scope = Path(root) / "Grimsburg S03 2026 [10of13Ew0]=raw=check"
            peer = Path(root) / "west" / "Grimsburg S03 [2of_w0]"
            scope.mkdir()
            peer.mkdir(parents=True)
            for n in range(1, 12):
                (scope / f"Grimsburg.S03E{n:02}.720p.mkv").write_bytes(b"abc")
            (peer / "Grimsburg.S03E01.1080p.mkv").write_bytes(b"xyz")
            (Path(root) / "1.json").write_text(json.dumps({"results": [release("Grimsburg S03E12 480p")]}))
            folders = [scope, peer]
            def children(root):
                return [dict(path=str(p), is_dir=1) for p in folders if p.parent == root]

            with patch.object(recovery.sorter, "load_library_index", return_value=True), \
                    patch.object(recovery.sorter, "indexed_children", side_effect=children):
                def plan():
                    return recovery.recover(scope, 1, 12)

                self.assertNotIn("selection", plan())
                with patch.dict(recovery.os.environ, MEDIA_RECOVERY_PEER=str(peer)):
                    approved = plan()["selection"]
                    folders.append(Path(root) / "Grimsburg S03 [12Ew0]")
                    self.assertNotIn("selection", plan())
                    folders.pop()
                    for name in ("Grimsburg S03 2025 [2of_w0]", "Grimsburg S03 [1of12Ew0]",
                                 "Grimsburg S03 [1of_w0]=unc", "Grimsburg S02 [1of_w0]"):
                        other = peer.parent / name
                        other.mkdir()
                        (other / "Grimsburg.S03E01.mkv").write_bytes(b"abc")
                        with patch.dict(recovery.os.environ, MEDIA_RECOVERY_PEER=str(other)):
                            with self.assertRaises(ValueError):
                                plan()
                    for name in ("Grimsburg.S03E12.mkv.!qB", "other.mkv", "Grimsburg.S03E01-E12.mkv"):
                        extra = peer / name
                        extra.write_bytes(b"xyz")
                        with self.assertRaises(ValueError):
                            plan()
                        extra.unlink()
                    (peer / "Grimsburg.S03E12.1080p.mkv").write_bytes(b"xyz")
                    with self.assertRaises(ValueError):
                        recovery.recover(scope, 1, 12, approved)
                    client.return_value.request.assert_not_called()

    def test_partial_batch_detach_preserves_disabled_and_shared_files(self):
        from unittest.mock import Mock
        digest = "a" * 40
        with tempfile.TemporaryDirectory() as root:
            scope = Path(root) / "IDOLiSH7 S02 [13of_w0]"
            scope.mkdir()
            rows = [dict(name=f"[Erai-raws] IDOLiSH7 - Second Beat - {n} [1080p][Multiple Subtitle][851B61DF].mkv",
                         size=3, priority=int(n > 13), progress=1 if n > 13 else 0) for n in (13, 14, 15)]
            for row in rows[1:]:
                (scope / row["name"]).write_bytes(b"abc")
            self.assertEqual(recovery.review.episodes(scope.name, list(scope.iterdir()), lambda: [])[1].split(";")[0],
                             "Unqueued: 1,2,3,4,5,6,7,8,9,10,11,12,13")
            info = dict(hash=digest, save_path=str(scope), content_path=str(scope), progress=1, amount_left=0,
                        state="queuedUP")
            client = Mock()
            client.info.return_value = [info]
            client.files.return_value = rows
            client.delete.side_effect = lambda *args: setattr(client.info, "return_value", [])
            pins = Mock()
            pins.resolve.side_effect = lambda p: p
            receipt = dict(full_decode="pass", sha256="b"*64, size=3, english_subtitle_streams=[{"index": 2}])
            with patch.object(recovery.review.gate, "inspect_cached_receipt", return_value=receipt) as read:
                plan = recovery.detach_batch(client, scope, digest, pins)
                self.assertEqual(len(plan["files"]), 2)
                for record, key, changed in (
                    (info, "save_path", root), (info, "state", "moving"),
                    (info, "amount_left", 1), (rows[1], "progress", 0.5),
                    (rows[1], "name", "../" + rows[1]["name"]), (rows[0], "size", 4),
                ):
                    with self.subTest(field=key), patch.dict(record, {key: changed}):
                        with self.assertRaises(ValueError):
                            recovery.detach_batch(client, scope, digest, pins, plan["selection"])
                rows[1]["priority"] = 0
                with self.assertRaises(ValueError):
                    recovery.detach_batch(client, scope, digest, pins, plan["selection"])
                rows[1]["priority"] = 1
                client.delete.assert_not_called()
                read.side_effect = AssertionError("decode receipt must not be read")
                result = recovery.detach_batch(client, scope, digest, pins, plan["selection"])
                client.delete.assert_called_once_with(digest, False)
                self.assertTrue(result["detached"])
                read.assert_not_called()
                self.assertEqual(len(list(scope.iterdir())), 2)

    def test_disjoint_partial_batch_detach_does_not_require_decode_receipt(self):
        from unittest.mock import Mock
        digest = "c" * 40
        with tempfile.TemporaryDirectory() as root:
            scope = Path(root) / "Kowabon S01 2015 [3of13Ew0]"
            scope.mkdir()
            for n in range(1, 4):
                (scope / f"Kowabon - {n:02} (720p).mkv").write_bytes(b"old")
            rows = []
            for n in range(1, 14):
                name = f"Kowabon.S01E{n:02}.mkv"
                selected = n > 3
                rows.append(dict(name=name, size=6, priority=int(selected),
                                 progress=int(selected)))
                if selected:
                    (scope / name).write_bytes(b"new123")
            info = dict(hash=digest, save_path=str(scope), content_path=str(scope), progress=1,
                        amount_left=0, state="queuedUP")
            client = Mock()
            client.info.return_value = [info]
            client.files.return_value = rows
            client.delete.side_effect = lambda *args: setattr(client.info, "return_value", [])
            pins = Mock()
            pins.resolve.side_effect = lambda p: p
            duplicate = scope / "Kowabon - 04 (720p).mkv"
            duplicate.write_bytes(b"old")
            with patch.object(recovery.review.gate, "inspect_cached_receipt",
                              side_effect=AssertionError("decode receipt must not be read")) as read:
                with self.assertRaisesRegex(ValueError, "already exists"):
                    recovery.detach_batch(client, scope, digest, pins)
                duplicate.unlink()
                plan = recovery.detach_batch(client, scope, digest, pins)
                self.assertEqual({record["episode"] for record in plan["files"]}, set(range(4, 14)))
                self.assertEqual({record["verification"] for record in plan["files"]},
                                 {"qbt-complete-size-match"})
                result = recovery.detach_batch(client, scope, digest, pins, plan["selection"])
                self.assertTrue(result["detached"])
                read.assert_not_called()
            self.assertEqual(len(list(scope.iterdir())), 13)

    def test_isami_singles_match_only_the_first_season(self):
        aliases = {"soarhighisami", "tobeisami"}
        dvd = "[Soldado-Subs]_Tobe!_Isami_01_[DVD][846E0CDB].mkv"
        web = "[Soldado-Subs] Tobe! Isami - 02 [1080p][WEB][D1D3DE07].mkv"
        both = "[Soldado-Subs] Soar High! Isami (Tobe! Isami) - 04 (S01E04) (AMZN 1080p H264 E-AC3) [3EDA1371]"
        for ep, name in ((1, dvd), (2, web), (4, both)):
            rows = [release(name)]
            self.assertIsNotNone(select(rows, [], 1, ep, aliases, []))
            self.assertIsNone(select(rows, [], 2, ep, aliases, []))
            self.assertIsNone(select(rows, [], 1, ep, {"other"}, []))
            self.assertIsNone(select(rows, [dict(name=name, hash="b"*40)], 1, ep, aliases, []))
        self.assertIsNone(select([release(both.replace("S01E04", "S01E06"))], [], 1, 4, aliases, []))
        self.assertIsNone(select([release("Tobe! Isami vol 01-10")], [], 1, 1, aliases, []))

    def test_chicchana_second_season_excludes_ova_and_first_season(self):
        name = "[Doremi].12-Sai.Chicchana.Mune.no.Tokimeki.S2.Episode.07.[1280x720].[C6D5156A].mkv"
        rows = [release(name.replace(".S2.", ".OAV."), size=10),
                release(name.replace(".S2.", "."), size=20), release(name, "c", seeds=3)]
        aliases = {"12sai", "chicchanamunenotokimeki", "12saichicchanamunenotokimeki"}
        self.assertIsNone(select(rows[:2], [], 2, 7, aliases, []))
        self.assertEqual(select(rows, [], 2, 7, aliases, [])["index"], 2)
        self.assertIsNone(select(rows, [dict(name=name, hash="d"*40)], 2, 7, aliases, []))
        self.assertIsNone(select(rows, [], 1, 7, aliases, []))

    def test_batch_year_must_match_staging_year(self):
        aliases = {"billsincluded"}
        scope = Path("/library/Bill's Included S01 2026 [6-6of6Ew0]=check")
        rows = [dict(path="TV/Bills Included 2026 S01E06 The Replacement.mkv", length=800)]
        keys = recovery.batch_aliases(scope, 1, aliases)
        self.assertEqual(recovery.batch_priorities(rows, 1, keys, [], {6}), [1])
        self.assertEqual(aliases, {"billsincluded"})
        for year in ("2025", ""):
            other = Path(str(scope).replace("2026", year))
            with self.assertRaises(ValueError):
                recovery.batch_priorities(rows, 1, recovery.batch_aliases(other, 1, aliases), [], {6})

    def test_raw_fallback_is_bound_to_reviewed_hash_and_missing_episodes(self):
        from unittest.mock import Mock
        client = Mock()
        client.info.return_value = []
        row = release("[Ohys-Raws] Ozmafia!! (MX 1280x720 x264 AAC)")
        files = [dict(path=f"Season/[Ohys-Raws] Ozmafia!! - {ep} (MX 1280x720 x264 AAC).mp4",
                      length=800) for ep in ("08", "03", "12 END")]
        def preview():
            client.request.return_value = json.dumps({"infohash_v1": "a"*40, "info": {"files": files}})
            return recovery.batch_preview(client, row, 1, {"ozmafia"}, [], {8, 12})
        with patch.dict("os.environ", MEDIA_RAW_BATCH_HASH="b"*40):
            with self.assertRaisesRegex(ValueError, "English"):
                preview()
        with patch.dict("os.environ", MEDIA_RAW_BATCH_HASH="a"*40):
            plan = preview()
            self.assertEqual(plan["priorities"], [1, 0, 1])
            self.assertTrue(plan["english_unverified"])
            files[0]["path"] = files[0]["path"].replace("08", "08 END")
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                preview()

    def test_unlabelled_pack_requires_english_on_each_selected_episode(self):
        from unittest.mock import Mock
        client = Mock()
        client.info.return_value = []
        row = release("Bills Included 2026 S01 1080p WEB-DL HEVC x265 BONE")
        files = [dict(path=f"Season/Bills.Included.S01E0{ep}.1080p.ENG.mkv", length=800)
                 for ep in (1, 2, 6)]
        def preview():
            client.request.return_value = json.dumps({"infohash_v1": "a"*40, "info": {"files": files}})
            return recovery.batch_preview(client, row, 1, {"billsincluded"}, [], {1, 2})
        files[2]["path"] = "Season/Bills.Included.S01E06.mkv"
        self.assertEqual(preview()["priorities"], [1, 1, 0])
        for suffix in ("MULTi.mkv", "mkv", "DUAL.mkv"):
            files[1]["path"] = "English/Bills.Included.S01E02." + suffix
            with self.assertRaisesRegex(ValueError, "English"):
                preview()
        client.info.return_value = [{"hash": "a"*40}]
        client.request.reset_mock()
        with self.assertRaises(ValueError):
            preview()
        client.request.assert_not_called()

    def test_subsplease_batch_hint_requires_matching_members(self):
        from unittest.mock import Mock
        client = Mock()
        client.info.return_value = []
        row = release("[SubsPlease] I-Chu - Halfway Through the Idol (01-12) (1080p) [Batch]")
        def preview(group):
            files = [{"path": f"TV/[{group}] I-Chu - Halfway Through the Idol - 09 (1080p) [ABCDEF12].mkv",
                      "length": 800}]
            client.request.return_value = json.dumps({"infohash_v1": "a"*40, "info": {"files": files}})
            return recovery.batch_preview(client, row, 1, {"ichuhalfwaythroughtheidol"}, [], {9})
        self.assertEqual(preview("SubsPlease")["priorities"], [1])
        with self.assertRaises(ValueError):
            preview("Other")

    def test_batch_waits_for_checking_to_finish_before_selection(self):
        from unittest.mock import Mock
        client = Mock()
        client.info.side_effect = [[{"state": s}] for s in ("checkingResumeData", "checkingDL", "stoppedDL")]
        with patch.object(recovery.time, "sleep"):
            self.assertEqual(recovery.wait_for_owner(client, "a"*40), [{"state": "stoppedDL"}])
        client.request.assert_not_called()

    def test_delayed_add_polls_same_hash(self):
        from unittest.mock import Mock
        client = Mock()
        client.info.side_effect = [[], [{"state": "stoppedDL"}], [{"state": "stoppedDL"}], [{"state": "stalledDL"}]]
        with patch.object(recovery.time, "sleep"):
            self.assertEqual(recovery.wait_for_owner(client, "a"*40), [{"state": "stoppedDL"}])
            self.assertEqual(recovery.wait_for_owner(client, "a"*40, started=True), [{"state": "stalledDL"}])
        self.assertEqual(client.info.call_count, 4)
        client.request.assert_not_called()

    def test_batch_requires_exact_priorities_and_flat_paths(self):
        batch = dict(files=[dict(path="TV/01.mkv", length=5), dict(path="TV/02.mkv", length=7)],
                     priorities=[0, 1])
        files = [dict(name="02.mkv", size=7, priority=1), dict(name="01.mkv", size=5, priority=0)]
        recovery.verify_batch_selection(batch, files)
        for change in (dict(priority=1), dict(name="TV/01.mkv"), dict(size=6)):
            with self.assertRaises(ValueError):
                recovery.verify_batch_selection(batch, [files[0], {**files[1], **change}])

    def test_batch_preview_excludes_owned_episodes_and_rejects_ambiguity(self):
        rows = [{"path": f"Season/[Erai-raws] IDOLiSH7 - Second Beat - {n:02} [1080p][Multiple Subtitle][1FA7BBB5].mkv",
                 "length": 800} for n in range(1, 16)]
        def preview():
            return recovery.batch_priorities(rows, 2, {"idolish7secondbeat"}, [], {14, 15})
        self.assertEqual(preview(), [0] * 13 + [1, 1])
        rows.append(rows[-1])
        with self.assertRaises(ValueError):
            preview()
        rows[-1] = {"path": "../evil.exe", "length": 1}
        with self.assertRaises(ValueError):
            preview()

    def test_segment_number_alone_cannot_resolve_competing_orders(self):
        prefix = "Mike.Judges.Beavis.and.Butt.Head.S04E"
        for ep, title in [(21, "Court.Mandated.AA"), (23, "Cornholiozilla")]:
            rows = [release(prefix + str(ep) + "." + text, size=10)
                    for text in ("720p", "Put.Down", "Wrong.Title")]
            aliases = {"mikejudgesbeavisandbutthead"}
            self.assertIsNone(select(rows, [], 4, ep, aliases, []))
            rows.append(release(prefix + str(ep) + "." + title + ".720p", "b"))
            self.assertEqual(select(rows, [], 4, ep, aliases, [])["index"], 3)

    def test_worker_surfaces_only_fresh_actionable_search_evidence(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(recovery.search, "STATE_DIR", Path(folder)):
            path = Path(folder) / "123.json"
            rows = [release("Example.Show.S02E03.English"), release("Example.Show.S02E04 [Error]: 503")]
            path.write_text(json.dumps({"results": rows}))
            note = recovery.cached_options([], 2, {"exampleshow"}, [], {3, 4})
            self.assertIn("E03: search 123", note)
            self.assertNotIn("E04:", note)
            self.assertNotIn("magnet", note)
            with patch.object(recovery, "select") as select_mock:
                recovery.cached_options([], 2, {"othershow"}, [], {3})
                select_mock.assert_not_called()
            other = Path(folder) / "456.json"
            other.write_text(json.dumps({"results": [release("Example.Show.S02E03", "b")]}))
            queue = [dict(hash="b"*40, name="Renamed")]
            self.assertNotIn("search 123", recovery.cached_options(queue, 2, {"exampleshow"}, [], {3}))
            recovery.os.utime(path, (1, 1))
            self.assertNotIn("search 123", recovery.cached_options([], 2, {"exampleshow"}, [], {3}))
            self.assertEqual(recovery.cached_options([], 2, {"exampleshow"}, [], set()), "")

    def test_cached_followup_queues_unowned_gap_but_not_stalled_owner(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(recovery.search, "STATE_DIR", Path(folder)), \
                patch.object(recovery, "recover") as apply, \
                patch.object(recovery.review, "live_queue") as live_queue:
            scope = recovery.sorter.ANIME_STAGING / "Example Show S02 [1-2of4Ew0]"
            rows = [release("Example.Show.S02E03.English.720p", "c", seeds=6),
                    release("Example.Show.S02E04.English.720p", "d", seeds=9)]
            (Path(folder) / "123.json").write_text(json.dumps({"results": rows}))
            queue = [dict(name="Example.Show.S02E03.720p", hash="a" * 40,
                          state="stalledDL", progress=0, num_seeds=0,
                          added_on=1, last_activity=1)]
            apply.side_effect = [dict(selection="exact-plan"),
                                 dict(state="queued", reason="queuedDL")]
            live_queue.return_value = queue + [dict(name="Example.Show.S02E04.English.720p",
                                                    hash="d" * 40, state="queuedDL", progress=0)]

            result = recovery.queue_cached_gaps(scope, queue, 2, {"exampleshow"}, [], {3, 4})

            self.assertEqual([item["episode"] for item in result["queued"]], [4])
            self.assertEqual(result["stalled"], [3])
            self.assertEqual([call.args[2] for call in apply.call_args_list], [4, 4])
            self.assertEqual(apply.call_args_list[1].args[3], "exact-plan")
            self.assertEqual(result["unresolved"], [])
            live_queue.assert_called_once_with()

    def test_followup_worker_records_qb_confirmed_queue_result(self):
        def check(scope, lane, *, on_gaps):
            self.assertEqual(lane, "episode-coverage")
            on_gaps([], 2, {"exampleshow"}, [], {3})
            return "review", "Unqueued: 3; qB: none"

        output = io.StringIO()
        with patch.dict(recovery.os.environ, {
                "MEDIA_REVIEW_SCOPE": "/library/Example Show S02 [1-2of3Ew0]",
                "MEDIA_REVIEW_LANE": "episode-coverage"}, clear=True), \
                patch.object(recovery.review, "review", side_effect=check), \
                patch.object(recovery, "queue_cached_gaps", return_value={
                    "queued": [dict(episode=3, hash="c" * 40, state="downloading")],
                    "stalled": [], "unresolved": [], "errors": []}), \
                redirect_stdout(output):
            recovery.run_followup()

        result = json.loads(output.getvalue())
        self.assertEqual(result["state"], "completed")
        self.assertIn("E03", result["reason"])
        self.assertIn("downloading", result["reason"])

    def test_apply_rechecks_evidence_ownership_and_mount_before_post(self):
        scope = recovery.sorter.ANIME_STAGING / "Terror Man S01 [1of_w0]"
        candidate = release("Terror.Man.S01E02.720p.English")
        queue = []

        def review(path, lane, *, on_gaps):
            return recovery.review.episodes(path.name, [Path("Terror.Man.S01E01.mkv")],
                                            lambda: queue, path, lambda keys: [scope], on_gaps=on_gaps)

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(recovery.search, "STATE_DIR", Path(folder)), \
                patch.object(recovery.sorter, "manual_alias_rows", return_value=[]), \
                patch.object(recovery.review, "review", side_effect=review), \
                patch.object(recovery, "PinnedPaths"), patch.object(recovery, "preflight") as mount, \
                patch.object(recovery.sorter, "QbtClient") as client:
            path = Path(folder) / "1.json"
            path.write_text(json.dumps({"results": [candidate]}))
            plan = recovery.recover(scope, 1, 2)
            approved = plan["selection"]
            path.write_text(json.dumps({"results": [dict(candidate, nbSeeders=99)]}))
            with self.assertRaisesRegex(ValueError, "Selection changed"):
                recovery.recover(scope, 1, 2, approved)
            path.write_text(json.dumps({"results": [candidate]}))
            queue.append(dict(name="Terror.Man.S01E02.mkv", hash="b"*40, state="queuedDL"))
            with self.assertRaisesRegex(ValueError, "No current eligible"):
                recovery.recover(scope, 1, 2, approved)
            queue.clear()
            mount.side_effect = RuntimeError("offline")
            with self.assertRaisesRegex(RuntimeError, "offline"):
                recovery.recover(scope, 1, 2, approved)
            client.return_value.request.assert_not_called()
            mount.side_effect = None
            client.return_value.info.return_value = [dict(save_path=str(scope), state="queuedDL")]
            self.assertEqual(recovery.recover(scope, 1, 2, approved)["state"], "queued")
            client.return_value.info.assert_called_once_with("a"*40)
            client.return_value.request.assert_called_once()
            self.assertEqual(client.return_value.request.call_args.args[2]["savepath"], str(scope))

    def test_provider_errors_and_non_episodes_are_not_releases(self):
        for name in ("Example.Show.S02E03 [Error]: HTTP 503", "Example.Show.S02E03-04",
                     "Example.Show.S02E03.exe", "Example.Show.S02E03.Sample.720p",
                     "Example.Show.S02E03.720p.CAM", "Example.Show.S02E03.720p.S01E02",
                     "Other.Show.S02E03", "Example.Show.S01E03"):
            with self.subTest(name=name):
                self.assertIsNone(select([release(name)], [], 2, 3, {"exampleshow"}, []))

    def test_multi_alone_does_not_identify_english(self):
        name = "Blue.Lights.S02E01"
        rows = [release(name + ".MULTi.1080p.WEB.x264-AMB3R", size=1514107077),
                release("Blue Lights S02E01 480p x264-mSD", "b", size=434055706)]
        self.assertEqual(select(rows, [], 2, 1, {"bluelights"}, [])["index"], 1)
        self.assertFalse(select(rows[:1], [], 2, 1, {"bluelights"}, [])["english_marker"])
        rows.append(release(name + ".MULTi.ENG.720p", "c", size=501000000))
        self.assertEqual(select(rows, [], 2, 1, {"bluelights"}, [])["index"], 2)

    def test_smallest_seeded_english_and_renamed_owner(self):
        name = "Example.Show.S02E03.720p"
        rows = [release(name, size=1), release(name + ".English", "b", size=30),
                release(name + ".ESub", "c", size=15), release(name + ".English", "d", seeds=0, size=2)]
        result = select(rows, [], 2, 3, {"exampleshow"}, [])
        self.assertEqual(result["index"], 2)
        self.assertIsNone(select(rows, [dict(hash="c"*40, name="Elsewhere")], 2, 3, {"exampleshow"}, []))

    def test_kiff_metadata_wait_requires_full_week_and_no_activity(self):
        name = "Kiff S02E23 Arrested Dehelenment"
        owner = dict(name=name + " XviD-AFG", hash="a"*40, state="metaDL",
                     added_on=1, last_activity=1, progress=0, dlspeed=0,
                     size=0, content_path="", num_seeds=0, num_complete=0)
        rows = [release(owner["name"], seeds=3), release(name + " 1080p", "b", seeds=4)]
        with patch.object(recovery.time, "time", return_value=604801):
            def choose(**changes):
                return select(rows, [dict(owner, **changes)], 2, 23, {"kiff"}, [])

            for changes in (dict(added_on=2), dict(last_activity=2), dict(last_activity=0),
                            dict(dlspeed=1), dict(progress=.1), dict(num_seeds=1),
                            dict(size=10), dict(content_path="/video"), dict(state="pausedDL")):
                self.assertIsNone(choose(**changes), changes)
            self.assertEqual(choose()["index"], 1)
            rows[1]["nbSeeders"] = 3
            self.assertIsNone(choose())

    def test_stalled_requires_distinct_better_seeded_hash(self):
        name = "Example.Show.S02E03.480p"
        queue = [dict(hash="a"*40, name=name, num_complete=2, num_seeds=0,
                      state="stalledDL", added_on=1, last_activity=1, progress=0)]
        rows = [release(name, seeds=4), release(name + ".New", "b", 4)]
        self.assertIsNone(select(rows, queue, 2, 3, {"exampleshow"}, []))
        rows[1]["nbSeeders"] = 5
        self.assertEqual(select(rows, queue, 2, 3, {"exampleshow"}, [])["index"], 1)
        queue.append(dict(name="Example.Show.S02E03.720p", state="metaDL", hash="f"*40))
        self.assertIsNone(select(rows, queue, 2, 3, {"exampleshow"}, []))


if __name__ == "__main__":
    unittest.main()

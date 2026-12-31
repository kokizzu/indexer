import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_indexed_scope as review


class FollowUpTest(unittest.TestCase):
    def test_mixed_order_requires_exact_playback_and_all_stories(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            root = Path(tmp).resolve()
            scope = root / "Miraculous Tales of Ladybug and Cat Noir S06 [1-18,20-26of26Ew0]=check"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = root / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review','Ambiguous title or numbering: E22','old')",
                             (str(scope),))
            manifest = {}
            for i in range(1, 30):
                name = f"Miraculous.Tales.Of.Ladybug.Cat.Noir.S06E{min(i, 23):02}.Cut{i}.mkv"
                (scope / name).write_bytes(b"x")
                manifest[name] = [1, i if i <= 26 else i-12, f"{i:064x}"]
            digests = {name: data[2] for name, data in manifest.items()}
            def receipt(db, path, info):
                return digests[path.name], "{}"
            with patch.object(review.gate, "ROOT", root), patch.object(review, "bound_receipt", receipt):
                (root / "receipts.sqlite").touch()
                def refresh(token=None):
                    return review.refresh_gap(db, scope, token, stories=manifest)
                plan = refresh()
                self.assertEqual(plan["state"], "completed")
                self.assertIn("26", plan["reason"])
                manifest[name][1] = 3
                with self.assertRaises(ValueError):
                    refresh(plan["token"])
                first = next(iter(manifest))
                manifest[first][1] = 2
                with self.assertRaises(ValueError):
                    refresh()
                manifest[first][1] = 1
                digests[first] = "a" * 64
                with self.assertRaises(ValueError):
                    refresh()
                digests[first] = manifest[first][2]
                self.assertTrue(refresh(refresh()["token"])["applied"])

    def test_disjoint_legacy_season_refresh_requires_both_exact_ranges(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            root = Path(tmp).resolve()
            scope = root / "Black Clover S02 2026 [13Ew0]=check"
            peer = root / "Black Clover [170of_w83]=horri=480p"
            peer.mkdir()
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.side_effect = lambda path: path
            for n in range(1, 184):
                folder = peer if n <= 170 else scope
                (folder / f"[SubsPlease] Black Clover - {n:02} (480p) [A87443EA].mkv").touch()
            db = root / "progress.sqlite"
            old = f"Possible season overlap (1); verify editions: {peer}"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')", (str(scope), old))
            with patch.object(review.sorter, "load_library_index", return_value=True), patch.object(
                    review.sorter, "indexed_children", return_value=[
                        {"path": str(path), "is_dir": 1} for path in (scope, peer)]):
                self.assertEqual(review.review(scope, "episode-coverage"),
                                 ("completed", review.KNOWN_COVERAGE + "13"))
                plan = review.refresh_gap(db, scope)
                self.assertEqual(plan["outcome"], "changed", plan)
                self.assertEqual(plan["reason"], review.KNOWN_COVERAGE + "13")
                extra = peer / "[SubsPlease] Black Clover - 171 (480p).mkv"
                extra.touch()
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])
                extra.unlink()
                next(scope.glob("*183 *")).unlink()
                self.assertNotEqual(review.refresh_gap(db, scope)["outcome"], "changed")

    def test_reviewed_complete_releases_require_the_whole_matching_set(self):
        ko = "K.O. Beast, KO Seiki Beast Sanjuushi, KO Century Beast Warriors OVA S01 1992 [7Ew0]"
        garo = "Garo: Vanishing Line (2017) S01 [24Ew0]"
        crcs = "8B4AF7F6 2D7D5C18 BF85958A 21187104 82D1375F CF5DCF4D A5732BF5".split()
        files = [Path(f"KO_Century_Beast_{i:02}[10bit-h.264-AAC][SSP-Corp][{crc}].mkv")
                 for i, crc in enumerate(crcs, 1)]
        self.assertEqual(review.episodes(ko, files), ("completed", review.KNOWN_COVERAGE + "7 (reviewed batch)"))
        for wrong in (files[:-1], files + files[:1], files[1:] + files[1:2],
                      [Path("S01E01-Sword [FC3BF1B1].mkv"), *files[1:]]):
            self.assertNotEqual(review.episodes(ko, wrong)[0], "completed")
        self.assertNotEqual(review.episodes(garo, files)[0], "completed")
        self.assertNotEqual(review.episodes(ko.replace("7Ew", "6Ew"), files)[0], "completed")
        tags = review.REVIEWED_BATCHES["Garo: Vanishing Line (2017) S01"][1].split()
        garo_files = [Path(f"S01E{i:02}-Title [{tag}].mkv") for i, tag in enumerate(tags, 1)]
        garo_files[14] = Path("S01E15-El Dorado [44857945].mkv")
        self.assertEqual(review.episodes(garo, garo_files)[0], "completed")
        garo_files[14] = Path("S01E15-El Dorado [00000000].mkv")
        self.assertEqual(review.episodes(garo, garo_files)[0], "review")

    def test_animation_break_refresh_keeps_released_gaps(self):
        for label, first, total, resume in (
                ("From Far Away, Kanata kara", 13, 24, "2027-01-03"),
                ("Spirit Circle", 8, 18, "2027-01-08")):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(review, "PinnedPaths") as pins, \
                    patch.object(review.sorter, "load_library_index", return_value=True), \
                    patch.object(review.sorter, "manual_alias_rows", return_value=[]), \
                    patch.object(review, "live_queue", return_value=[]), \
                    patch.object(review.time, "time", return_value=1798588800):
                scope = Path(tmp) / f"{label} S01 2026 [{first-1}of{total}Ew0]"
                scope.mkdir()
                pins.return_value.__enter__.return_value.resolve.return_value = scope
                for ep in range(1, first):
                    (scope / f"[SubsPlease] {label.split(', ')[-1]} - {ep:02} (480p).mkv").touch()
                db = scope.parent / "progress.sqlite"
                tail = ",".join(map(str, range(first, total+1)))
                old = f"Episode recovery: Unqueued: {tail}; qB: none; stalled 7d: none; " \
                      "No safe fresh cached source for E" + tail.replace(",", ",E")
                with sqlite3.connect(db) as conn:
                    conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                    conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                                 "(?,'episode-coverage','review',?,'old')", (str(scope), old))
                def children(root):
                    return [dict(path=str(scope), is_dir=1)] if root == review.sorter.ANIME_STAGING else []
                with patch.object(review.sorter, "indexed_children", side_effect=children):
                    plan = review.refresh_gap(db, scope)
                    self.assertEqual(plan["state"], "review")
                    self.assertIn(f"Unqueued: none; scheduled: {tail};", plan["reason"])
                    self.assertTrue(review.refresh_gap(db, scope, plan["token"])["applied"])
                    _, reason = review.episodes(scope.name, sorted(scope.iterdir())[1:], lambda: [])
                    self.assertIn("Unqueued: 1; scheduled:", reason)
                aliases = review.title_keys(label)
                self.assertFalse(review.scheduled_holds(aliases, 2, 1798588800))
                with patch.object(review.time, "strftime", return_value=resume):
                    self.assertNotIn(first, review.scheduled_holds(aliases, 1, 1798588800))

    def test_scheduled_tail_updates_reason_without_promoting(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Wentworth Prison Beyond Bars S01 [3of_w0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            self.enterContext(patch.object(review.sorter, "load_library_index", return_value=True))
            self.enterContext(patch.object(review.sorter, "indexed_children", side_effect=lambda root:
                              [{"path": str(scope), "is_dir": 1}] if root == review.sorter.WESTERN_FINAL else []))
            self.enterContext(patch.object(review, "live_queue", return_value=[]))
            clock = self.enterContext(patch.object(review.time, "time", return_value=1798588800))
            db = scope.parent / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')", (str(scope), review.UNKNOWN_TOTAL))
            for ep in range(1, 4):
                (scope / f"Wentworth.Prison.Beyond.Bars.S01E{ep:02}.mkv").touch()
            plan = review.refresh_gap(db, scope)
            self.assertIn("Unqueued: 4; scheduled: 5,6;", plan["reason"])
            self.assertEqual(plan["state"], "review")
            clock.return_value += 7 * 86400
            with self.assertRaises(ValueError):
                review.refresh_gap(db, scope, plan["token"])
            new = review.refresh_gap(db, scope)
            self.assertIn("Unqueued: 4,5; scheduled: 6;", new["reason"])
            self.assertTrue(review.refresh_gap(db, scope, new["token"])["applied"])

    def test_unknown_total_refresh_requires_exact_coverage(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Bookish S02 [6of_w0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            self.enterContext(patch.object(review.sorter, "load_library_index", return_value=True))
            self.enterContext(patch.object(review.sorter, "indexed_children", side_effect=lambda root:
                              [{"path": str(scope), "is_dir": 1}] if root == review.sorter.WESTERN_FINAL else []))
            db = scope.parent / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review','Contiguous so far; authoritative total unknown','old')",
                             (str(scope),))
            for ep in range(1, 7):
                (scope / f"Bookish.S02E{ep:02}.mkv").touch()
            plan = review.refresh_gap(db, scope)
            self.assertEqual(plan["reason"], "Local numbering covers known season total 6")
            (scope / "Bookish.S02E02.mkv").unlink()
            with patch.object(review, "live_queue", return_value=[]):
                self.assertNotIn("token", review.refresh_gap(db, scope))
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])

    def test_subtitle_refresh_keeps_forced_only_episodes_under_review(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Boots S01 [-3,5-8of_w0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            lane = "english-subtitles"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                for name in (lane, "episode-coverage"):
                    conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                                 "(?,?,'review',?,'old')", (str(scope), name, review.NESTED_REVIEW))
            for ep in range(1, 9):
                (scope / f"Boots.S01E{ep:02}.mkv").touch()

            def streams(original, file):
                return [{"forced": file.stem.endswith(("03", "04")), "title": "English"}], False

            with patch.object(review, "tracks", side_effect=streams):
                plan = review.refresh_gap(db, scope, lane=lane)
                self.assertEqual(plan["state"], "review")
                self.assertIn("(2/8): Boots.S01E03.mkv, Boots.S01E04.mkv", plan["reason"])
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, "wrong", lane=lane)
                review.refresh_gap(db, scope, plan["token"], lane=lane)
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"], lane=lane)
                (scope / "Boots.S01E09.mkv").touch()
                grown = review.refresh_gap(db, scope, lane=lane)
                self.assertEqual(grown["outcome"], "changed")
                self.assertIn("(2/9):", grown["reason"])
                self.assertEqual(grown["state"], "review")
                (scope / "Boots.S01E10.mkv").touch()
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, grown["token"], lane=lane)
                current = review.refresh_gap(db, scope, lane=lane)
                review.refresh_gap(db, scope, current["token"], lane=lane)
                self.assertEqual(review.refresh_gap(db, scope, lane=lane)["outcome"], "unchanged")
                (scope / "Boots.S01E10.mkv").unlink()
                self.assertEqual(review.refresh_gap(db, scope, lane=lane)["outcome"], "held")
                (scope / "Boots.S01E03.mkv").unlink()
                (scope / "Boots.S01E04.mkv").unlink()
                self.assertEqual(review.refresh_gap(db, scope, lane=lane)["outcome"], "held")
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT reason FROM media_ops_followups WHERE lane='episode-coverage'")
                                 .fetchone(), (review.NESTED_REVIEW,))

    def test_unlabelled_dialogue_requires_review_and_no_conflicting_tags(self):
        scope = Path("/season")
        video = scope / "Gift.2026.S01E08.mkv"
        selection = {video.name: [3, "a" * 64]}
        stream = dict(index=3, codec_type="subtitle", codec_name="subrip")
        metadata = dict(streams=[stream])
        with patch.object(review, "probe_metadata", return_value=(metadata, False)), \
                patch("inspect_embedded_subtitle.reviewed_english") as verify:
            self.assertEqual(review.subtitles(scope, [video])[0], "review")
            for tags in ({"language": "kor"}, {"title": "Signs"}, {"language": "und", "title": "French"}):
                stream["tags"] = tags
                with self.assertRaises(ValueError):
                    review.subtitles(scope, [video], selection)
            verify.assert_not_called()
            for tags in ({}, {"language": "und"}):
                stream["tags"] = tags
                state, reason = review.subtitles(scope, [video], selection)
                self.assertEqual(state, "completed")
                self.assertIn("1 unlabelled", reason)
                verify.assert_called_with(video, selection[video.name], metadata)

    def test_partial_dialogue_keeps_head_girl_review_open(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Head Girl S01 [6Ew0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            lane = "english-subtitles"
            names = [f"Head.Girl.S01E{i:02}.mkv" for i in range(1, 7)]
            for name in names:
                (scope / name).touch()
            prefix = "Check hardsubs, sidecars or dialogue "
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,?,'review',?,'old')", (str(scope), lane,
                             prefix + "(4/6): " + ", ".join(names[i] for i in (1, 2, 4))))
            choices = {names[i]: [2, "a"*64] for i in (2, 4, 5)}
            metadata = {"streams": [dict(index=2, codec_type="subtitle", tags={})]}

            def tracks(original, file):
                return ([{"forced": False, "title": "English"}] if original.name in (names[0], names[3]) else []), False

            with patch.object(review, "tracks", side_effect=tracks), \
                    patch.object(review, "probe_metadata", return_value=(metadata, False)), \
                    patch("inspect_embedded_subtitle.reviewed_english") as verify:
                plan = review.refresh_gap(db, scope, lane=lane, reviewed_tracks=choices)
                self.assertEqual(verify.call_count, 3)
                self.assertEqual(plan["state"], "review")
                self.assertEqual(plan["reason"], prefix + "(1/6): " + names[1])
                changed = {**choices, names[2]: [2, "b"*64]}
                with self.assertRaisesRegex(ValueError, "changed since preview"):
                    review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=changed)
                applied = review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=choices)
                self.assertTrue(applied["applied"])
                self.assertEqual(applied["state"], "review")
                refresh = review.refresh_gap(db, scope, lane=lane)
                self.assertEqual(refresh["previous"], plan["reason"])
                self.assertEqual(refresh["outcome"], "held")
                self.assertNotIn("token", refresh)
                with self.assertRaisesRegex(ValueError, "No changed"):
                    review.refresh_gap(db, scope, plan["token"], lane=lane)
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=choices)

    def test_forced_dialogue_needs_exact_reviewed_track_and_fresh_preview(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Beyond the Bar S01 2025 KOREAN [12Ew0]=check"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            lane = "english-subtitles"
            video = scope / "Beyond.the.Bar.S01E08.mkv"
            video.touch()
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,?,'review',?,'old')", (str(scope), lane,
                             "Check hardsubs, sidecars or dialogue (1/1): " + video.name))
            choices = {video.name: [2, "a" * 64]}
            metadata = {"format": {"duration": "3900"}, "streams": [
                dict(index=2, codec_type="subtitle", disposition={"forced": 1}, tags={"language": "eng"})]}
            with patch.object(review, "probe_metadata", return_value=(metadata, False)), \
                    patch("inspect_embedded_subtitle.reviewed_english") as verify:
                self.assertEqual(review.refresh_gap(db, scope, lane=lane)["state"], "review")
                verify.assert_not_called()
                plan = review.refresh_gap(db, scope, lane=lane, reviewed_tracks=choices)
                self.assertEqual(plan["state"], "completed")
                verify.assert_called_once_with(video, choices[video.name], metadata)
                for changed in ({"other.mkv": choices[video.name]}, {video.name: [3, "a"*64]},
                                {video.name: [2, "b"*64]}):
                    with self.assertRaises(ValueError):
                        review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=changed)
                verify.side_effect = ValueError("not full dialogue")
                with self.assertRaisesRegex(ValueError, "not full dialogue"):
                    review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=choices)
                verify.side_effect = None
                applied = review.refresh_gap(db, scope, plan["token"], lane=lane, reviewed_tracks=choices)
                self.assertTrue(applied["applied"])

    def test_confirmed_seasons_offer_only_stale_gaps(self):
        for title, folder, total, stale, recent in (
            ("Beyond the Bar", "S01 2025 KOREAN [-3,5-12of12Ew0]=check", 12, 4, ()),
            ("The Romanoffs", "S01 2018 [2-5,7of8Ew0]", 8, 1, (6, 8)),
        ):
            with self.subTest(title=title):
                prefix = title.replace(" ", ".") + ".S01E"
                files = [Path(f"{prefix}{n:02}.720p.WEB.mkv") for n in range(1, total + 1)
                         if n not in (stale, *recent)]
                queue = [dict(name=f"{prefix}{stale:02}.720p.WEB", added_on=1, last_activity=1,
                              state="metaDL" if not recent else "stalledDL", progress=0,
                              num_seeds=0, dlspeed=0, size=0, content_path="")]
                queue.extend(dict(name=f"{prefix}{n:02}.2160p.WEB", state="stalledDL",
                                  progress=.99, added_on=1, last_activity=999999)
                             for n in recent)
                offered = []
                with patch.object(review.time, "time", return_value=1000000):
                    review.episodes(f"{title} {folder}", files, lambda: queue,
                                    on_gaps=lambda *args: offered.append(args[-1]))
                self.assertEqual(offered, [{stale}])
                self.assertEqual(review.season_identity(title, 1)[2], {total})
                self.assertFalse(review.season_identity(title, 2)[2])

    def test_buried_hearts_recovery_excludes_active_owners(self):
        title = "Buried Hearts S01 2025 [-6,9,11-13,15-16of16Ew0]=check"
        gaps = {7, 8, 10, 14}
        files = [Path(f"Buried.Hearts.S01E{n:02}.720p.HEVC.x265-MeGusta.mkv")
                 for n in range(1, 17) if n not in gaps]
        queue = [dict(name=f"Buried.Hearts.S01E{n:02}.mkv", state="stalledDL",
                      last_activity=1, added_on=1, progress=0) for n in gaps]
        for expected in (gaps, gaps - {10}):
            offered = []
            review.episodes(title, files, lambda: queue,
                            on_gaps=lambda q, season, aliases, ranges, eligible: offered.append(eligible))
            self.assertEqual(offered, [expected])
            queue.append(dict(name="Buried.Hearts.S01E10.mkv", state="downloading"))

    def test_deadfish_audio_tag_does_not_hide_versioned_episodes(self):
        for name in ("Suzakinishi The Animation", "Wagamama High Spec"):
            files = [Path(f"[DeadFish] {name} - {ep} [720p][AAC].mp4")
                     for ep in ("01v3", "02v2", "03", "04")]
            files.append(Path(f"[HorribleSubs] {name} - 01 [480p].mkv"))
            state, reason = review.episodes(name + " S01 [4of12Ew0]", files, queue_reader=lambda: [])
            self.assertEqual(state, "review")
            self.assertTrue(reason.startswith("Unqueued: 5,6,7,8,9,10,11,12; qB: none;"), reason)
            for stem in (name + " - 01 - Special", name + " - 01-03", "Unrelated - 01"):
                self.assertIsNone(review.member_number("[DeadFish] " + stem + " [720p][AAC]",
                                                       1, {review.norm(name)}, []))

    def test_paw_palaces_counts_distinct_episodes_across_releases(self):
        title = "Zi Jin Yu Miao Fang, Paws & Palaces, Paw and Palaces S01 2025 [16Ew0]=check"
        files = [Path(f"[SubsPlease] Paw and Palaces - {n:02} (480p) [BF90BC2B].mkv")
                 for n in range(1, 17)]
        files[12] = Path("[SubsPlease] Paw and Palaces - 13 (480p) [2C095164] [JPN].mkv")
        files += [Path(f"[Gecko] Paw & Palaces - S01E{n} [IQ.WEB-DL 1920x808 AVC, AAC, M-SUB][178F952E].mkv")
                  for n in (13, 14)]
        self.assertEqual(review.episodes(title, files), ("completed", review.KNOWN_COVERAGE + "16"))
        self.assertEqual(review.episodes(title, files[1:])[0], "review")

    def test_qbt_checksum_only_wrapper_is_not_an_episode_or_a_gap_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Boots S01 [8Ew0]"
            wrapper = scope / (".qbt-" + "a" * 40) / "[Gecko] Boots [2025, IQ.WEB-DL]"
            wrapper.mkdir(parents=True)
            for ext in ("md5", "sha256", "ed2k"):
                (wrapper / (wrapper.name + "." + ext)).touch()
            for n in range(1, 9):
                (scope / f"Boots.S01E{n:02}.mkv").touch()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            self.enterContext(patch.object(review.sorter, "load_library_index", return_value=True))
            self.enterContext(patch.object(review.sorter, "indexed_children", side_effect=lambda root:
                              [{"path": str(scope), "is_dir": 1}] if root == review.sorter.WESTERN_FINAL else []))

            def coverage():
                return review.review(scope, "episode-coverage", queue_reader=self.fail, on_gaps=self.fail)

            self.assertEqual(coverage()[0], "completed")
            extra = wrapper / "hidden.mkv"
            extra.touch()
            self.assertEqual(coverage()[1], review.NESTED_REVIEW)
            extra.unlink()
            checksum = wrapper / (wrapper.name + ".md5")
            checksum.unlink()
            checksum.symlink_to(scope / "Boots.S01E01.mkv")
            self.assertEqual(coverage()[1], review.NESTED_REVIEW)
            checksum.unlink()
            checksum.touch()
            (scope / "Boots.S01E05.mkv").unlink()
            self.assertEqual(coverage()[1], review.NESTED_REVIEW)

    def test_boots_flattened_wrapper_refresh_requires_complete_known_season(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Boots S01 [-3,5-8of_w0]"
            stem = "Boots.S01E04.720p.HEVC.x265-MeGusta"
            wrapper = scope / ("www.UIndex.org    -    " + stem)
            screens = wrapper / "Screens"
            screens.mkdir(parents=True)
            (screens / "screen0001.png").touch()
            (wrapper / (stem + ".nfo")).touch()
            for n in range(1, 9):
                (scope / (stem.replace("E04", f"E{n:02}") + ".mkv")).touch()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            self.enterContext(patch.object(review.sorter, "load_library_index", return_value=True))
            self.enterContext(patch.object(review.sorter, "indexed_children", side_effect=lambda root:
                              [{"path": str(scope), "is_dir": 1}] if root == review.sorter.WESTERN_FINAL else []))
            db = scope.parent / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review','Nested or non-regular content; check scope','old')",
                             (str(scope),))
            plan = review.refresh_gap(db, scope)
            self.assertEqual(plan["state"], "completed")
            (screens / "hidden.mkv").touch()
            with self.assertRaises(ValueError):
                review.refresh_gap(db, scope, plan["token"])
            (screens / "hidden.mkv").unlink()
            (wrapper / "extra.jpg").symlink_to(scope)
            self.assertNotIn("token", review.refresh_gap(db, scope))
            (wrapper / "extra.jpg").unlink()
            (scope / (stem.replace("E04", "E05") + ".mkv")).unlink()
            self.assertEqual(review.review(scope, "episode-coverage", queue_reader=self.fail,
                                           on_gaps=self.fail)[0], "review")
            self.assertNotIn("token", review.refresh_gap(db, scope))
            (scope / (stem.replace("E04", "E05") + ".mkv")).touch()
            self.assertTrue(review.refresh_gap(db, scope, plan["token"])["applied"])

    def test_ambiguous_member_refresh_preserves_edition_review(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Gift, Gipeuteu S01 2026 [1-1,4,8of12Ew0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            old = "Ambiguous title or numbering: Gift.2026.S01E01.mkv"
            overlap = "Possible season overlap (1); verify editions: /west/Gift 2026 S01 [4-4of_w0]"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')", (str(scope), old))
            with patch.object(review, "review", return_value=("review", overlap)) as inspect:
                plan = review.refresh_gap(db, scope)
                self.assertEqual(plan["outcome"], "changed")
                inspect.return_value = ("completed", review.KNOWN_COVERAGE + "12")
                self.assertEqual(review.refresh_gap(db, scope)["outcome"], "held")
                inspect.return_value = ("review", overlap + " changed")
                with self.assertRaisesRegex(ValueError, "changed since preview"):
                    review.refresh_gap(db, scope, plan["token"])
                inspect.return_value = ("review", overlap)
                review.refresh_gap(db, scope, plan["token"])
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT state, reason FROM media_ops_followups").fetchall(),
                                 [("review", overlap)])

    def test_narumi_short_aliases_exclude_main_series(self):
        title = review.sorter.NARUMI_LABEL + " S01 2026 [4Ew0]"
        files = [Path(f"[ASW] Kaijuu 8-gou - Narumi no Heijitsu - {ep:02} [1080p HEVC].mkv")
                 for ep in range(1, 5)]
        english = Path("Kaiju.No.8.Original.Short.Anime.Narumis.Week.at.Work.S01E01.1080p.mkv")
        self.assertEqual(review.episodes(title, files + [english], self.fail),
                         ("completed", review.KNOWN_COVERAGE + "4"))
        self.assertIn("Ambiguous", review.episodes(
            title, files + [Path("Kaiju.No.8.S01E01.1080p.mkv")], self.fail)[1])
        self.assertNotIn(4, review.season_identity(review.sorter.NARUMI_LABEL, 2)[2])

    def test_gift_dated_episodes_and_queue_owner(self):
        title = "Gift, Gipeuteu S01 2026 [1-1,4,8of12Ew0]"
        files = [Path(f"Gift.2026.S01E{ep:02}.720p.HEVC.x265-MeGusta[EZTVx.to].mkv")
                 for ep in (1, 4, 8)]
        queue = lambda: [{"name": "Gift.2026.S01E02.720p.HEVC.x265-MeGusta.mkv", "progress": 0.5}]
        state, reason = review.episodes(title, files, queue)
        self.assertEqual(state, "review")
        self.assertIn("Unqueued: 3,5,6,7,9,10,11,12; qB: 2;", reason)
        for bad in ("Gift.2025.S01E02", "Gift.2026.S02E02", "The.Gift.2026.S01E02"):
            self.assertIn("Ambiguous", review.episodes(title, [Path(bad + ".mkv")], self.fail)[1])
        self.assertIn("Ambiguous", review.episodes(title.replace("2026", "2025"), files, self.fail)[1])
        scope = Path("/east") / title
        peer = Path("/west/Gift 2026 S01 [4-4of_w0]")
        with patch.object(review.sorter, "manual_alias_rows", return_value=[]):
            state, reason = review.episodes(title, files, self.fail, scope,
                                            lambda keys: [scope, peer] if "gift2026" in keys else [scope],
                                            on_gaps=self.fail)
        self.assertEqual(state, "review")
        self.assertIn("Possible season overlap", reason)

    def test_refresh_queued_recovery_is_not_completed_until_arrival(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Head Girl S01 [3-3,5-6of_w0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            old = ("Episode recovery: Unqueued: 1,2,4; qB: none; stalled 7d: none; "
                   "No safe fresh cached source for E01,E02,E04")
            queued = "Unqueued: none; qB: 1,2,4; stalled 7d: none; verify library aliases and total"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')", (str(scope), old))
            with patch.object(review, "review", return_value=("review", queued)) as inspect:
                plan = review.refresh_gap(db, scope)
                self.assertEqual(plan["outcome"], "changed")
                inspect.return_value = ("review", queued.replace("none; qB: 1,2,4", "4; qB: 1,2"))
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])
                inspect.return_value = ("review", queued)
                review.refresh_gap(db, scope, plan["token"])
                self.assertEqual(conn.execute("SELECT state,reason FROM media_ops_followups").fetchone(),
                                 ("review", queued))
                inspect.return_value = ("completed", review.KNOWN_COVERAGE + "6")
                final = review.refresh_gap(db, scope)
                review.refresh_gap(db, scope, final["token"])
                self.assertEqual(conn.execute("SELECT state FROM media_ops_followups").fetchone(), ("completed",))
            conn.close()

    def test_refresh_completed_recovery_only_after_last_arrival(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Anna Pigeon S01 2026 [10Ew0]"
            self.enterContext(patch.object(review.sorter, "load_library_index", return_value=True))
            self.enterContext(patch.object(review.sorter, "indexed_children", side_effect=lambda root:
                              [{"path": str(scope), "is_dir": 1}] if root == review.sorter.WESTERN_FINAL else []))
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            reason = ("Episode recovery: Unqueued: 5; qB: none; stalled 7d: none; "
                      "No safe fresh cached source for E05")
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')", (str(scope), reason))
            for episode in range(1, 11):
                (scope / f"Anna.Pigeon.S01E{episode:02d}.mkv").touch()
            plan = review.refresh_gap(db, scope)
            self.assertEqual(plan["state"], "completed")
            with patch.object(review, "review", return_value=("review", "Unqueued: 5")):
                self.assertNotIn("token", review.refresh_gap(db, scope))
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])
            review.refresh_gap(db, scope, plan["token"])
            self.assertEqual(conn.execute("SELECT state,generation FROM media_ops_followups").fetchone(),
                             ("completed", 2))
            with self.assertRaises(ValueError):
                review.refresh_gap(db, scope, plan["token"])
            conn.close()

    def test_refresh_covered_gaps_preserves_holds_and_rejects_stale_preview(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "AOTU World Reborn S01 [7-7of_w0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = Path(tmp) / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review','Unqueued: 1,2,3,4,5,6','old')", (str(scope),))
            reason = "Unqueued: none; qB: 6; stalled 7d: none; verify library aliases and total"
            with patch.object(review, "review", return_value=("review", reason)) as inspect:
                plan = review.refresh_gap(db, scope)
                inspect.assert_called_once_with(scope, "episode-coverage")
                self.assertEqual(conn.execute("SELECT updated_at FROM media_ops_followups").fetchone(), ("old",))
                inspect.return_value = ("review", "Possible season overlap")
                held = review.refresh_gap(db, scope)
                self.assertEqual(held["outcome"], "held")
                self.assertNotIn("token", held)
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])
                inspect.return_value = ("review", reason)
                review.refresh_gap(db, scope, plan["token"])
                self.assertEqual(conn.execute("SELECT reason,generation,state FROM media_ops_followups").fetchone(),
                                 (reason, 2, "review"))
                unchanged = review.refresh_gap(db, scope)
                self.assertEqual(unchanged["outcome"], "unchanged")
                self.assertNotIn("token", unchanged)
                with self.assertRaises(ValueError):
                    review.refresh_gap(db, scope, plan["token"])
                inspect.reset_mock()
                for state in ("pending", "blocked", "cancelled"):
                    with conn:
                        conn.execute("UPDATE media_ops_followups SET state=?,reason='Unqueued: 1,2'", (state,))
                    with self.assertRaises(ValueError):
                        review.refresh_gap(db, scope)
                inspect.assert_not_called()
            conn.close()

    def test_payload_evidence_requires_all_tracks_and_unchanged_file(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(review, "PinnedPaths") as pins:
            video = Path(temp).resolve() / "Blue Box S02E04.mkv"
            video.touch()
            pins.return_value.__enter__.return_value.resolve.return_value = video
            streams = [{"index": i, "codec_type": kind}
                       for i, kind in enumerate(("video", "audio", "subtitle", "audio"))]
            with patch.object(review, "cached_probe", return_value={"streams": streams}), \
                    patch.object(review.subprocess, "run") as run:
                run.return_value.stderr = ""
                rows = [f"{i},{kind},SHA256={'abc'[i] * 64}\n" for i, kind in enumerate("vaa")]
                run.return_value.stdout = "".join(rows)
                result = review.edition_probe(video, payloads=True)
                self.assertEqual(result["av_payload_sha256"], {"0": "a"*64, "1": "b"*64, "3": "c"*64})
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
                self.assertEqual([cmd[i+1] for i, opt in enumerate(cmd) if opt == "-map"],
                                 ["0:0", "0:1", "0:3"])
                for bad in (rows[:2], rows[::-1], rows + rows, ["invalid"]):
                    run.return_value.stdout = "".join(bad)
                    with self.assertRaises(ValueError):
                        review.edition_probe(video, payloads=True)
                run.return_value.stdout = "".join(rows)
                run.side_effect = lambda *a, **kw: (video.write_bytes(b"changed"), run.return_value)[1]
                with self.assertRaisesRegex(ValueError, "changed"):
                    review.edition_probe(video, payloads=True)

    def test_dated_gaps_do_not_imply_a_full_season(self):
        def check(region, owned, queue=()):
            title = f"The 1 Percent Club {region}"
            files = [Path(f"{title} S04E{n:02}.mkv") for n in owned]
            gaps = set()
            state, reason = review.episodes(f"{title} S04 [2-3,5of_w0]", files, lambda: list(queue),
                                            on_gaps=lambda *args, **kw: gaps.update(args[-1]))
            self.assertEqual(state, "review", reason)
            return gaps

        self.assertEqual(check("AU", [2, 3, 5]), {1, 4})
        self.assertEqual(check("AU", [2, 3, 5], [{"name": "The 1 Percent Club AU S04E01"}]), {4})
        self.assertEqual(check("AU", [1, 3, 4, 6]), set())
        self.assertEqual(check("US", [2, 3, 5]), set())
        self.assertEqual(check("AU", range(1, 6)), set())

    def test_airing_gap_recovery_does_not_infer_final_count(self):
        title = "90 Day Fiancé: The Other Way S08 2026 [10of_w0]=check"
        def check(numbers, queued=()):
            files = [Path(f"90.Day.Fiance.The.Other.Way.S08E{n:02}.mkv") for n in numbers]
            gaps = []
            state, reason = review.episodes(title, files, lambda: list(queued),
                                            on_gaps=lambda *args: gaps.extend(args[-1]))
            self.assertEqual(state, "review", reason)
            return gaps

        owned = [*range(1, 12), 13]
        self.assertEqual(check(owned), [12])
        self.assertEqual(check(owned, [{"name": "90 Day Fiance The Other Way S08E12"}]), [])
        self.assertEqual(check(range(1, 14)), [])
        self.assertEqual(check([*range(1, 13), 15]), [])

    def test_short_series_gaps_exclude_owned_versions_and_specials(self):
        for title, release, count, total in (
            ("Kaijuu Girls, Ultra Kaijuu Gijinka Keikaku, Kaiju Girls",
             "Kaijuu Girls: Ultra Kaijuu Gijinka Keikaku", 5, 12),
            ("Double Circle", "Double Circle", 3, 6),
            ("Ozmafia!!", "Ozmafia!!", 3, 12),
        ):
            suffix = "" if title == "Ozmafia!!" else " - ONA"
            files = [Path(f"[DeadFish] {release} - {n:02}{'v3' if n == 1 else ''}{suffix} [720p][AAC].mp4")
                     for n in range(1, count + 1)]
            offered = []
            review.episodes(f"{title} S01 2016 [{count}of{total}Ew0]", files, lambda: [],
                            on_gaps=lambda *args: offered.append(args[-1]))
            self.assertEqual(offered, [set(range(count + 1, total + 1))], title)
            aliases, ranges, _ = review.season_identity(title, 1)
            self.assertIsNone(review.member_number(files[0].stem, 2, aliases, ranges))
            if suffix:
                for tag in ("OVA", "Special"):
                    self.assertIsNone(review.member_number(files[0].stem.replace("ONA", tag), 1, aliases, ranges))

    def test_teekyuu_absolute_members_and_other_pack_owners(self):
        for season, start in ((5, 49), (7, 73), (9, 97)):
            aliases, ranges, _ = review.season_identity("Teekyuu", season)
            for n in range(start - 1, start + 13):
                stem = f"[Erai-raws] Teekyuu {season} - {n} [720p]"
                expected = n - start + 1 if start <= n < start + 12 else None
                self.assertEqual(review.member_number(stem, season, aliases, ranges), expected)
            for other in (5, 7, 9):
                pack = f"[Erai-raws] Teekyuu {other} - 01 ~ 12 [720p][Multiple Subtitle]"
                result = review.queue_coverage([{"name": pack}], season, aliases, ranges, {2}, 0)
                self.assertEqual(result["state"], "queue-review" if other == season else "checked")

    def test_teekyuu_numbered_seasons_use_local_episode_numbers(self):
        for season, year, owned, marker in (
            (5, 2015, {1}, "1"),
            (7, 2016, {1}, "1"),
            (9, 2017, {1, 2, 5, 7}, "-2,5,7"),
        ):
            title = f"Teekyuu S{season:02} {year} [{marker}of12Ew0]"
            files = [Path(f"[DeadFish] Teekyuu {season} - {n:02} [720p][AAC].mp4") for n in owned]
            offered = []
            review.episodes(title, files, lambda: [],
                            on_gaps=lambda *args: offered.append(args[-1]))
            self.assertEqual(offered, [set(range(1, 13)) - owned])
            aliases, ranges, _ = review.season_identity("Teekyuu", season)
            for stem in ("Teekyuu 3 - 01", "Teekyuu - 01", f"Teekyuu {season} - 01 - Special",
                         f"Teekyuu {season} - 13", "Takamiya Nasuno Desu!: Teekyuu Spin-off - 01"):
                self.assertIsNone(review.member_number(stem, season, aliases, ranges), stem)

    def test_transforming_girls_repeated_episode_must_agree(self):
        stem = "Transforming Girls - [Henkei Shoujo] (2017) - S01E02 - 002 - Rin [WEBDL-1080p][8bit][x264][AAC2.0][EN+JA]-S1PH3R"
        aliases = {"henkeishoujo"}
        self.assertEqual(review.member_number(stem, 1, aliases, []), 2)
        self.assertIsNone(review.member_number(stem.replace("002", "003"), 1, aliases, []))
        self.assertIsNone(review.member_number(stem, 2, aliases, []))

    def test_rainy_cocoa_hawaii_uses_third_season_local_numbers(self):
        title = "Ame-iro Cocoa in Hawaii, Rainy Cocoa in Hawaii S03 2016 [2of12Ew0]"
        files = [Path(f"[DeadFish] Ame-iro Cocoa in Hawaii - {n:02} [720p][AAC].mp4") for n in (1, 2)]
        offered = []
        review.episodes(title, files, lambda: [], on_gaps=lambda *args: offered.append(args[-1]))
        self.assertEqual(offered, [set(range(3, 13))])
        for other in ("Rainy Cocoa", "Ame-iro Cocoa, Side G"):
            self.assertIsNone(review.member_number(other + " - 03", 3, {"rainycocoainhawaii"}, []))
        self.assertIsNone(review.member_number(files[0].stem, 1, {"ameirococoainhawaii"}, []))

    def test_akakill_theater_has_separate_coverage_from_tv(self):
        scope = Path("Akame ga Kill! Theater, Akame ga Kill! Gekijou, AkaKill! Theater S01 2014 [2-2,4-8of24Ew0]")
        tv = Path("Akame ga Kill! 2014 [24EwE]")
        files = [Path(f"[DeadFish] Akame ga Kill! Theater - {ep:02} - ONA [{720 if ep == 8 else 480}p][AAC].mp4")
                 for ep in (2, 4, 5, 6, 7, 8)]
        offered = []
        review.episodes(scope.name, files, lambda: [], scope, lambda _: [scope, tv],
                        on_gaps=lambda *args: offered.append(args[-1]))
        self.assertEqual(offered, [{1, 3, *range(9, 25)}])
        aliases, ranges, totals = review.season_identity("AkaKill! Theater", 1)
        self.assertEqual(totals, {24})
        self.assertIsNone(review.member_number("Akame ga Kill! - 01", 1, aliases, ranges))
        self.assertEqual(review.member_number("Akame ga Kill! Gekijou - 01", 1, aliases, ranges), 1)

    def test_girl_zoo_excludes_new_chapter_but_keeps_real_overlap(self):
        scope = Path("Wake Up, Girl Zoo! S01 2014 [1of10Ew0]")
        peer = Path("Wake Up, Girls! New Chapter [13-13of_w0]")
        video = Path("[DeadFish] Wake Up, Girl Zoo! - 01v2 - ONA [480p][AAC].mp4")
        offered = []
        review.episodes(scope.name, [video], lambda: [], scope, lambda _: [scope, peer],
                        on_gaps=lambda *args: offered.append(args[-1]))
        self.assertEqual(offered, [set(range(2, 11))])
        same = Path("Wake Up Girl Zoo S01 [2-2of_w0]")
        aliases = review.title_keys("Wake Up, Girl Zoo!")
        self.assertEqual(review.season_overlaps(scope, 1, aliases, [scope, peer, same]), {str(same)})

    def test_short_series_verified_counts_offer_only_missing_episodes(self):
        cases = (
            ("Elsword El-ui Yeoin S01 [1of12Ew1]",
             "[Group] Elsword El Lady - 01 ENG SUB [HD][720p][AVC][AAC].mp4", 1, 12),
            ("Magica Wars S01 2014 [16-16of26Ew0]",
             "[DeadFish] Mahou Shoujo Taisen - 16v2 [720p][AAC].mp4", 16, 26),
            ("Guru Guru Puchi Anime Gekijou S01 2017 [1of24Ew0]",
             "[DeadFish] Guruguru Petit Anime Gekijou - 01 [720p][AAC].mp4", 1, 24),
            ("Kantoku Fuyuki Todoki, Insufficient Direction S01 2014 [10-10of13Ew0]",
             "[DeadFish] Kantoku Fuyuki Todoki - 10v2 [720p][AAC].mp4", 10, 13),
            ("Chou Shounen Tanteidan NEO, Super Boy Detective NEO S01 2017 [2-2of13Ew0]",
             "[DeadFish] Chou Shounen Tanteidan Neo - 02 [720p][AAC].mp4", 2, 13),
            ("3-Nen D-Gumi Glass no Kamen, The Glass Mask Year 3 Class D S01 2016 [13-13of13Ew0]",
             "[HorribleSubs] 3-Nen D-Gumi Glass no Kamen - 13 [480p].mkv", 13, 13),
        )
        for title, filename, existing, total in cases:
            with self.subTest(title=title):
                offered = []
                review.episodes(title, [Path(filename)], lambda: [], on_gaps=lambda *args: offered.append(args[-1]))
                self.assertEqual(offered, [set(range(1, total + 1)) - {existing}])
        self.assertNotIn(13, review.season_identity("Glass no Kamen", 1)[2])

    def test_coppelion_legacy_folder_offers_only_missing_tv_episodes(self):
        scope = Path("Coppelion [1of_w0]")
        self.assertEqual(review.split_title(scope), ("Coppelion", 1))
        self.assertIsNone(review.split_title(Path("Coppelion Special [1of_w0]"))[1])
        self.assertNotIn(13, review.season_identity("Coppelion", 2)[2])
        offered = []
        review.episodes(scope.name, [Path("[DeadFish] Coppelion - 01 [720p][AAC].mp4")],
                        lambda: [], on_gaps=lambda *args: offered.append(args[-1]))
        self.assertEqual(offered, [set(range(2, 14))])

    def test_elsword_web_pack_matches_only_main_episodes(self):
        aliases, ranges, totals = review.season_identity("Elsword El-ui Yeoin", 1)
        self.assertEqual(totals, {12})
        stem = "[MemeRIP] Elsword᎓ El Lady - 12 [WEB 1080p60 VP9 OPUS][E770E070]"
        self.assertEqual(review.member_number(stem, 1, aliases, ranges), 12)
        self.assertEqual(review.member_number(stem.replace("12 ", "02 ").replace("p60", "p"),
                                              1, aliases, ranges), 2)
        for other in ("13", "NCOP"):
            self.assertIsNone(review.member_number(stem.replace("12 ", other + " "), 1, aliases, ranges))
        self.assertIsNone(review.member_number(stem, 2, aliases, ranges))
        self.assertIsNone(review.member_number(stem, 1, {"other"}, ranges))

    def test_nasuno_short_release_name_does_not_match_teekyuu(self):
        aliases, ranges, totals = review.season_identity("Takamiya Nasuno Desu!: Teekyuu Spin-off", 1)
        stem = "[Commie] Takamiya Nasuno Desu! - 01 [A24A2396]"
        self.assertEqual(review.member_number(stem, 1, aliases, ranges), 1)
        self.assertEqual(totals, {12})
        self.assertIsNone(review.member_number("Teekyuu - 01", 1, aliases, ranges))
        self.assertIsNone(review.member_number(stem, 2, aliases, ranges))
        self.assertIsNone(review.member_number("Takamiya Nasuno Desu! Special - 01", 1, aliases, ranges))

    def test_cocoa_cr_release_tag_does_not_change_episode_identity(self):
        stem = "[Fumei] Ame-iro Cocoa in Hawaii - 04 (CR 1080p) [5621D909]"
        aliases = {"ameirococoainhawaii"}
        self.assertEqual(review.member_number(stem, 3, aliases, []), 4)
        self.assertIsNone(review.member_number(stem, 1, aliases, []))
        for invalid in ("04-05", "13"):
            self.assertIsNone(review.member_number(stem.replace("04 ", invalid + " "), 3, aliases, []))

    def test_gakkatsu_broadcast_revisions(self):
        for tag in ("01", "02v2", "03v3", "25"):
            stem = f"[Silent-Raws] Gakkatsu! 2nd Season - {tag} (NHK-E 1280x720 x264 AAC)"
            self.assertEqual(review.member_number(stem, 2, {"gakkatsu"}, []), int(tag[:2]))
            self.assertIsNone(review.member_number(stem, 1, {"gakkatsu"}, []))
            self.assertIsNone(review.member_number(stem, 2, {"other"}, []))

    def test_rolling_specials_are_pairs_not_tv_episodes(self):
        title = "Rolling☆Girls: Chibi☆Rolling☆Girls Korokoro Gekijou"
        folder = title + " [10of12Ew0]"
        def pair(first, last):
            return Path(f"[DeadFish] {title} - {first:02} & {last:02} - Specials - Batch [BD][720p][AAC].mp4")

        files = [pair(n, n + 1) for n in range(1, 10, 2)]
        self.assertIn("Missing local episodes [11, 12]", review.episodes(folder, files)[1])
        self.assertEqual(review.episodes(folder, files + [pair(11, 12)])[0], "completed")
        self.assertIn("Ambiguous", review.episodes(folder, files + [pair(10, 12)])[1])
        self.assertEqual(review.episodes("Rolling☆Girls S01 [10of12Ew0]", files)[0], "review")

    def test_ordinal_season_requires_matching_title_and_number(self):
        stem = "[DeadFish] Gakkatsu! 2nd Season - 01 [720p][AAC]"
        for season, aliases in ((1, {"gakkatsu"}), (2, {"another"})):
            self.assertIsNone(review.member_number(stem, season, aliases, []))
        self.assertIsNone(review.member_number(stem.replace("2nd", "2th"), 2, {"gakkatsu"}, []))

    def test_deadfish_short_series_gaps(self):
        for folder, title, suffix, owned, gaps in (
            ("Gakkatsu! S02 2013 [2of25Ew0]",
             "Gakkatsu! 2nd Season", "", [1, 2], set(range(3, 26))),
            ("Henkei Shoujo, Transforming Girls S01 2017 [1of5Ew0]",
             "Henkei Shoujo", " - ONA", [1], {2, 3, 4, 5}),
            ("Busou Chuugakusei, Basket Army S01 2011 [4-4of5Ew0]",
             "Busou Chuugakusei: Basket Army", "", [4], {1, 2, 3, 5}),
            ("Koitabi: True Tours Nanto, Love Journey: True Tours Nanto S01 2013 [2of6Ew0]",
             "Koitabi: True Tours Nanto", " - Special", [1, 2], {3, 4, 5, 6}),
        ):
            with self.subTest(title=title):
                files = [Path(f"[DeadFish] {title} - {n:02}{suffix} [720p][AAC].mp4") for n in owned]
                offered = []
                review.episodes(folder, files, lambda: [], on_gaps=lambda *args: offered.append(args[-1]))
                self.assertEqual(offered, [gaps])
                wrong = Path(f"[DeadFish] {title} - 03 - OVA [720p][AAC].mp4")
                review.episodes(folder, files + [wrong], lambda: [],
                                on_gaps=lambda *args: self.fail("ambiguous edition"))

    def test_short_season_recovery_uses_actual_ranges(self):
        for title, year, first, last, total in (
            ("Kowabon", 2015, 1, 3, 13),
            ("Vampire Holmes", 2015, 1, 2, 12),
            ("Hagane Orchestra", 2016, 8, 12, 12),
        ):
            owned = range(first, last + 1)
            marker = str(last) if first == 1 else f"{first}-{last}"
            files = [Path(f"[DeadFish] {title} - {n:02} [720p][AAC].mp4") for n in owned]
            offered = []
            review.episodes(f"{title} S01 {year} [{marker}of{total}Ew0]", files, lambda: [],
                            on_gaps=lambda *args: offered.append(args[-1]))
            self.assertEqual(offered, [set(range(1, total + 1)).difference(owned)], title)

    def test_head_start_at_birth_missing_tail_and_alias_owner(self):
        title = "Head Start at Birth, 0-saiji Start Dash Monogatari S01 2024 [2of12Ew0]"
        files = [Path(f"Head.Start.at.Birth.S01E{n:02}.1080p.OV.WEB-DL.JPN.mkv") for n in (1, 2)]
        queue = [{"name": "[ToonsHub] 0-saiji Start Dash Monogatari S01E03 1080p ABEMA"},
                 {"name": "Head Start at Birth S02E04 1080p"}]
        offered = []
        review.episodes(title, files, lambda: queue, on_gaps=lambda *args: offered.append(args[-1]))
        self.assertEqual(offered, [set(range(4, 13))])
        aliases, _, totals = review.season_identity("0歳児スタートダッシュ物語", 1)
        self.assertIn("headstartatbirth", aliases)
        self.assertEqual(totals, {12})
        self.assertNotIn(12, review.season_identity("Head Start at Birth Special", 1)[2])

    def test_high_korea_native_owner(self):
        aliases, ranges, totals = review.season_identity("High Korea Under the Influence", 1)
        native = "High.Korea.약한.사람들.S01E02.1080p.mkv"
        self.assertEqual(review.queue_coverage([{"name": native}], 1, aliases, ranges, {2}, 0)["queued"], {2})
        self.assertEqual(totals, {7})
        self.assertIn("highkoreaundertheinfluence", review.season_identity("High Korea: 약한 사람들", 1)[0])
        self.assertNotIn("highkoreaundertheinfluence", review.season_identity("High Korea: 다른 사람들", 1)[0])

    def test_final_table_dated_korean_release(self):
        stem = "파이널 테이블.E03.261031.720p-NEXT"
        aliases, ranges, _ = review.season_identity("Final Table", 1)
        self.assertEqual(review.member_number(stem, 1, aliases, ranges), 3)
        self.assertIsNone(review.member_number(stem.replace("261031", "251031"), 1, aliases, ranges))
        self.assertIsNone(review.member_number(stem, 1, {"thefinaltable"}, ranges))
        self.assertIsNone(review.member_number(stem, 2, aliases, ranges))
        row = review.queue_coverage([{"name": stem + ".mp4"}], 1, aliases, ranges, {3}, 0)
        self.assertEqual(row["queued"], {3})

    def test_eastern_staging_gaps_require_exact_title_and_season(self):
        for title, season, total, gap in (
            ("A Love Other Than Yours", 1, 14, 14),
            ("Final Table", 1, 12, 3),
            ("LOL Last One Laughing Philippines", 2, 6, 4),
            ("Between Steps", 1, 12, None),
        ):
            files = [Path(f"{title} S{season:02}E{n:02}.mkv") for n in range(1, total + 1) if n != gap]
            gaps = []
            state, reason = review.episodes(f"{title} S{season:02} 2026 [1of_w0]", files, lambda: [],
                                            on_gaps=lambda *args: gaps.extend(args[-1]))
            self.assertEqual(review.season_identity(title, season)[2], {total})
            self.assertEqual(gaps, [gap] if gap else [], reason)
            self.assertEqual(state, "review" if gap else "completed")
            self.assertNotIn(total, review.season_identity(title + " Special", season)[2])
        self.assertNotIn(12, review.season_identity("The Final Table", 1)[2])
        self.assertNotIn(6, review.season_identity("LOL Last One Laughing Philippines", 1)[2])

    def test_video_packet_timing_ignores_late_subtitles_and_reordered_pts(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(review, "PinnedPaths") as pins:
            video = Path(temp).resolve() / "OP1.mkv"
            video.touch()
            pins.return_value.__enter__.return_value.resolve.return_value = video
            data = {"format": {"duration": "1303.000000"}, "streams": [
                {"index": 0, "codec_type": "video"},
                {"index": 2, "codec_type": "subtitle", "duration": "1303.000000"}]}
            with patch.object(review, "cached_probe", return_value=data), patch.object(review.subprocess, "run") as run:
                run.return_value.stderr = ""
                run.return_value.stdout = "0.0,0.04\n90.0,0.04\n89.96,0.04\n"
                result = review.edition_probe(video, video_timing=True)
                self.assertEqual(result["duration"], "1303.000000")
                self.assertEqual(result["video_packet_end"], 90.04)
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("-select_streams") + 1], "V:0")
                self.assertNotIn("-show_frames", args)
                self.assertTrue(args[-1].startswith("/proc/self/fd/"))
                for unknown in ("", "90.0,N/A\n", "N/A,0.04\n", "nan,1\n", "1,1\n" * 100001):
                    run.return_value.stdout = unknown
                    self.assertIsNone(review.edition_probe(video, video_timing=True)["video_packet_end"])
                run.return_value.stdout = "90.0,0.04\n"
                run.return_value.stderr = "truncated input"
                self.assertIsNone(review.edition_probe(video, video_timing=True)["video_packet_end"])
                with patch.object(review, "video_packet_end", side_effect=lambda p: p.write_bytes(b"x")):
                    with self.assertRaisesRegex(ValueError, "File changed"):
                        review.edition_probe(video, video_timing=True)

    def test_edition_probe_reuses_receipt_without_decoding(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(review, "PinnedPaths") as pins:
            video = Path(temp).resolve() / "[Group] Title S01E01.mkv"
            video.touch()
            pins.return_value.__enter__.return_value.resolve.return_value = video
            data = {"format": {"duration": "2016.980"}, "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:23:37.020000000"}},
                {"index": 1, "codec_type": "audio", "duration": "1417.010"},
                {"index": 2, "codec_type": "subtitle", "tags": {"duration": "00:33:36.980000000"}},
                {"index": 3, "codec_type": "subtitle"},
                {"index": 4, "codec_type": "attachment"},
            ]}
            with patch.object(review, "cached_probe", return_value=data), patch.object(review.subprocess, "run") as run:
                evidence = review.edition_probe(video)
                self.assertEqual(evidence["duration"], "2016.980")
                self.assertEqual(evidence["stream_durations"], [
                    {"index": 0, "type": "video", "seconds": None, "tag": "00:23:37.020000000"},
                    {"index": 1, "type": "audio", "seconds": "1417.010", "tag": None},
                    {"index": 2, "type": "subtitle", "seconds": None, "tag": "00:33:36.980000000"},
                    {"index": 3, "type": "subtitle", "seconds": None, "tag": None},
                ])
                self.assertEqual(evidence["source"], "receipt")
                run.assert_not_called()
            with patch.object(review, "cached_probe", return_value=None), patch.object(review.subprocess, "run") as run:
                run.return_value.stdout = review.json.dumps(data)
                fresh = review.edition_probe(video)
                self.assertEqual(fresh["source"], "ffprobe")
                self.assertEqual(fresh["stream_durations"], evidence["stream_durations"])
                self.assertEqual(run.call_args.args[0][0], "ffprobe")
                self.assertIn("-show_format", run.call_args.args[0])
            self.assertEqual(pins.return_value.__enter__.return_value.recheck.call_count, 2)

    def test_legacy_overlap_aliases_reach_scoped_query(self):
        cases = [
            ("003 - Seven Mortal Sins S01 [3-3of_w0]", "Sin Nanatsu no Taizai, Seven Mortal Sins S01 2017 [12E+1SPw0]", "sevenmortalsins"),
            ("Hitori no Shita - The Outcast S02 [22-22of_w0]", "Hitori no Shita S02 The Outcast S02 [24Ew0]=dup4.4GB", "hitorinoshita"),
            ("Golden Kamuy S05 [13-13of_w0]", "Golden Kamuy 2018 [62Ew0]", "goldenkamuy2018"),
        ]
        for name, other, key in cases:
            with self.subTest(name=name), patch.object(review.sorter, "manual_alias_rows", return_value=[]):
                scope = Path(name)
                result = review.episodes(name, [scope / "episode.mkv"], self.fail, scope,
                                         lambda keys: [scope, Path(other)] if key in keys else [scope])
                self.assertIn("overlap", result[1])
        self.assertFalse(review.season_overlaps(Path("Golden Kamuy S04"), 4,
                                                {"goldenkamuy"}, [Path("Golden Kamuy 2018 [62Ew0]")]))

    def test_movie_coverage_after_wrapper_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            base = Path(tmp).resolve()
            scope = base / "_wSequels" / "The Kissing Booth 2018 [w0]"
            scope.mkdir(parents=True)
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            video = scope / "The Kissing Booth 2018 720p WEB-HD 750 MB - iExTV.mp4"
            video.write_bytes(b"fixture")
            (scope / "iExTV.jpg").touch()
            lane = "episode-coverage"
            self.assertEqual(review.review(scope, lane)[0], "review")
            with patch.object(review.sorter, "WESTERN_MOVIE_ROOT", base), \
                    patch.object(review.sorter, "EASTERN_MOVIE_ROOT", base / "_em"):
                for bucket in ("_em", "_w2018", "_w201x"):
                    self.assertTrue(review.single_movie(base / bucket / scope.name, [video]))
                for bucket in ("_w2019", "_es", "_ws", "_as-new"):
                    self.assertFalse(review.single_movie(base / bucket / scope.name, [video]))
            with patch.object(review.sorter, "WESTERN_SEQUELS_ROOT", scope.parent):
                self.assertEqual(review.review(scope, lane, queue_reader=self.fail)[0], "completed")
                with patch.object(review, "subtitles", return_value=("review", "needs subtitles")):
                    self.assertEqual(review.review(scope, "english-subtitles")[0], "review")
                extra = scope / "Other.mkv"
                extra.touch()
                self.assertEqual(review.review(scope, lane)[0], "review")
                extra.unlink()
                for name in ("The Kissing Booth 2 2018", "Other 2018", "The Kissing Booth 2019",
                             "The Kissing Booth 2018 S01E01", "The Kissing Booth 2018 720p.sample"):
                    video = video.rename(scope / (name + ".mkv"))
                    self.assertEqual(review.review(scope, lane)[0], "review", name)

    def test_dated_husband_matches_sorter_folder_without_matching_other_years(self):
        title = "The Husband, Gyeolhonui Wanseong S01 2026 [12Ew0]"
        files = [Path(f"The.Husband.2026.S01E{n:02d}.720p.HEVC.x265-MeGusta.mkv") for n in range(1, 13)]
        files[1] = Path("The Husband 2026 S01E02 1080p DSNP WEB-DL AAC2 0 H 264-playWEB[EZTVx.to].mkv")
        self.assertEqual(review.episodes(title, files), ("completed", review.KNOWN_COVERAGE + "12"))
        self.assertEqual(review.episodes(title, files[:-1])[0], "review")
        for wrong in (title.replace("2026", "2025"), title.replace("S01", "S02"),
                      title.replace(", Gyeolhonui Wanseong", "")):
            self.assertEqual(review.episodes(wrong, files)[0], "review")

    def test_subtitles_accept_only_stable_image_only_screens(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(temp).resolve() / "The Husband 2026 S01 [1,3-12of_w0]"
            screens = scope / "Screens"
            screens.mkdir(parents=True)
            video = scope / "The.Husband.2026.S01E01.mkv"
            video.touch()
            (screens / "screen0001.jpg").touch()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            with patch.object(review, "subtitles", return_value=("completed", "English found")) as check:
                self.assertEqual(review.review(scope, "english-subtitles")[0], "completed")
                check.assert_called_once_with(scope, [video])
                self.assertEqual(review.review(scope, "episode-coverage")[0], "review")
                (screens / "screen0002.jpg").symlink_to(video)
                self.assertEqual(review.review(scope, "english-subtitles")[0], "review")
                (screens / "screen0002.jpg").unlink()

                def changed(*args):
                    (screens / "bonus.mkv").touch()
                    return "completed", "English found"

                check.side_effect = changed
                self.assertEqual(review.review(scope, "english-subtitles")[0], "review")
                self.assertEqual(review.review(scope, "english-subtitles")[0], "review")
                self.assertEqual(check.call_count, 2)

    def test_extras_preserve_review_without_hiding_main_subtitle_results(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(temp).resolve() / "Season [1Ew0]=unc"
            scope.mkdir()
            (scope / "Extras").mkdir()
            video = scope / "S01E01.mkv"
            video.touch()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            with patch.object(review, "subtitles", return_value=("completed", "English found")) as check:
                self.assertEqual(review.review(scope, "english-subtitles"),
                                 ("review", "Main videos (1): English found; Extras not checked"))
                check.assert_called_once_with(scope, [video])
                self.assertEqual(review.review(scope, "episode-coverage")[0], "review")
                (scope / "Extras").rename(scope / "Other")
                (scope / "Extras").symlink_to(scope / "Other")
                self.assertEqual(review.review(scope, "english-subtitles")[0], "review")
                self.assertEqual(check.call_count, 1)

    def test_subtitle_check_accepts_only_direct_batch_under_marked_title(self):
        batch = Path("/library/Zan S03 [13Ew0]/[gg] Zan - 01-13 Batch")
        with patch.object(review, "PinnedPaths", side_effect=RuntimeError("pin")) as pin:
            for scope, lane in ((batch, "episode-coverage"),
                                (batch / "child", "english-subtitles"),
                                (Path("/library/[raw]/batch"), "english-subtitles"),
                                (batch / "../other", "english-subtitles")):
                self.assertEqual(review.review(scope, lane)[0], "review")
            pin.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "pin"):
                review.review(batch, "english-subtitles")
            pin.assert_called_once_with([batch])

    def test_reviewed_special_allows_comparison_size_but_not_unknown_editions(self):
        title = "Yama no Susume, Encouragement of Climb, Kabette Kowakunai no Special 2013 [1Ew0]"
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "[DeadFish] Yama no Susume: Kabette Kowakunai no? - 13 - Special [BD][720p][AAC].mp4"
            with video.open("wb") as handle:
                handle.truncate(68242341)
            self.assertEqual(review.episodes(title + "=dup0.06GB", [video]), ("completed", review.SPECIAL_COVERAGE))
            for suffix in ("=unc", "=dup0.06GB=check", "=dupXGB"):
                self.assertEqual(review.episodes(title + suffix, [video])[0], "review")
            video.write_bytes(b"short")
            self.assertEqual(review.episodes(title + "=dup0.06GB", [video])[0], "review")

    def test_cognitive_computing_requires_one_complete_edition(self):
        title = ("Steins;Gate Soumei Eichi no Cognitive Computing, "
                 "The Sagacious Wisdom of Cognitive Computing 2014 [4Ew0]=dup0.12GB")
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for ep, (crc, size) in enumerate(zip(
                    ("1632B3E1", "63D868B5", "D9371AF9", "FBDAF734"),
                    (26072210, 38134588, 29058861, 29427807)), 1):
                path = Path(tmp) / f"[Trix] Steins;Gate - Soumei Eichi no Cognitive Computing - {ep:02} [{crc}].mkv"
                with path.open("wb") as handle:
                    handle.truncate(size)
                files.append(path)
            self.assertEqual(review.episodes(title, files, self.fail), ("completed", review.NUMBERED_SPECIAL_COVERAGE))
            self.assertEqual(review.episodes(title.replace("4Ew", "3Ew"), files, self.fail)[0], "review")
            self.assertEqual(review.episodes(title, files[:-1], self.fail)[0], "review")
            alternate = Path(tmp) / "[DeadFish] Steins;Gate: Soumei Eichi no Cognitive Computing - 04 - ONA [720p][AAC].mp4"
            with alternate.open("wb") as handle:
                handle.truncate(36714325)
            self.assertEqual(review.episodes(title, files[:-1] + [alternate], self.fail)[0], "review")
            files[0].write_bytes(b"short")
            self.assertEqual(review.episodes(title, files, self.fail)[0], "review")

    def test_season_zero_specials_stay_separate_from_tv(self):
        title = "Ladies versus Butlers! Specials [6Ew0]=unc"
        files = [Path(f"[DiabloTripleA] Ladies versus Butlers! - S00SP{ep:02}.mkv")
                 for ep in range(1, 7)]
        self.assertEqual(review.episodes(title, files[::-1], self.fail),
                         ("completed", review.NUMBERED_SPECIAL_COVERAGE))
        for wrong in (files[:-1], files[:-1] + files[:1], files + files[:1],
                      files[:-1] + [Path("[DiabloTripleA] Another - S00SP06.mkv")],
                      files[:-1] + [Path("[DiabloTripleA] Ladies versus Butlers! - S01E06.mkv")]):
            self.assertEqual(review.episodes(title, wrong, self.fail)[0], "review")
        self.assertEqual(review.episodes(title, files, self.fail, duplicate_peer="other")[0], "review")

    def test_numbered_specials_are_not_tv_gaps(self):
        title = "Teekyuu S03 Specials 2014 [2Ew0]"
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for ep, size in enumerate((62475110, 82198108), 1):
                path = Path(tmp) / f"[DeadFish] Teekyuu 3 - {ep:02} - Special [BD][720p][AAC].mp4"
                with path.open("wb") as handle:
                    handle.truncate(size)
                files.append(path)
            self.assertEqual(review.episodes(title, files),
                             ("completed", review.NUMBERED_SPECIAL_COVERAGE))
            for subset in (files[:1], files * 2, [files[0], files[0]]):
                self.assertEqual(review.episodes(title, subset)[0], "review")
            self.assertEqual(review.episodes(title.replace(" Specials", ""), files)[0], "review")
            files[1].write_bytes(b"short")
            self.assertEqual(review.episodes(title, files)[0], "review")

    def test_special_with_two_editions_requires_the_reviewed_pair(self):
        title = "Go! Go! 575, Meippai ni, Hajiketeru Special 2014"
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for name, size in review.SPECIAL_RELEASES[title].items():
                path = Path(tmp) / name
                with path.open("wb") as handle:
                    handle.truncate(size)
                files.append(path)
            self.assertEqual(review.episodes(title + " [1Ew0]", files, self.fail)[0], "completed")
            self.assertEqual(review.episodes(title + " [1Ew0]", files[:1], self.fail)[0], "review")
            self.assertEqual(review.episodes(title + " [2Ew0]", files, self.fail)[0], "review")

    def test_reviewed_special_refresh_excludes_other_episodes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            scope = Path(tmp).resolve() / "Musashino!, Musasi-no A Bonus Special 2025 [1Ew0]"
            scope.mkdir()
            pins.return_value.__enter__.return_value.resolve.return_value = scope
            db = scope.parent / "progress.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                conn.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                             "(?,'episode-coverage','review',?,'old')",
                             (str(scope), "No unique season; verify movie, special or series identity"))
            bonus = scope / "[ASW] Musashino! - 13 [1080p HEVC][FDD90EA6].mkv"
            with bonus.open("wb") as handle:
                handle.truncate(60547081)
            plan = review.refresh_gap(db, scope)
            self.assertEqual(plan["state"], "completed")
            other = scope / "[ASW] Musashino! - 12 [1080p HEVC][FDD90EA6].mkv"
            other.write_bytes(b"other")
            self.assertNotIn("token", review.refresh_gap(db, scope))
            with self.assertRaises(ValueError):
                review.refresh_gap(db, scope, plan["token"])
            saved = bonus.rename(scope.parent / bonus.name)
            self.assertNotIn("token", review.refresh_gap(db, scope))
            other.rename(bonus)
            self.assertNotIn("token", review.refresh_gap(db, scope))
            saved.replace(bonus)
            self.assertTrue(review.refresh_gap(db, scope, plan["token"])["applied"])

    def test_named_installments_without_season_tags(self):
        for title, total in (("PSYCHO-PASS 3", 8), ("Higurashi no Naku Koro ni Sotsu", 15)):
            label = f"{title} [{total}of_w0]"
            files = [Path(f"[SubsPlease] {title} - {n:02} (540p) [AF0C7626].mkv")
                     for n in range(1, total + 1)]
            with self.subTest(title=title):
                self.assertEqual(review.episodes(label, files, self.fail)[0], "completed")
                self.assertEqual(review.episodes(label, files[:-1] + files[:1], self.fail)[0], "review")
                self.assertEqual(review.episodes(label, files + [Path(f"{title} S01E01.mkv")])[0], "review")
                scope = Path("/staging") / label
                with patch.object(review.sorter, "manual_alias_rows", return_value=[]):
                    result = review.episodes(label, files, self.fail, scope,
                                             lambda keys: [scope, Path("/final") / f"{title} S03 [8Ew0]"])
                    self.assertIn("overlap", result[1])
        self.assertEqual(review.episodes("PSYCHO-PASS 3 - First Inspector [3of_w0]",
                                         [Path("PSYCHO-PASS 3 - First Inspector - 01.mkv")])[0], "review")

    def test_hotel_inhumans_local_and_absolute_counts(self):
        label = "Hotel Inhumans S02 2026 [12of_w0]=check"
        files = [Path(f"[ASW] Hotel Inhumans S2 - {n:02} [1080p HEVC].mkv") for n in range(1, 13)]
        self.assertIn("Unqueued: 13", review.episodes(label, files, lambda: [])[1])
        self.assertIn("qB: 13", review.episodes(label, files, lambda: [{"name": "Hotel Inhumans - 26.mkv"}])[1])
        files.append(Path("Hotel.Inhumans.S02E13.mkv"))
        self.assertEqual(review.episodes(label, files, self.fail)[0], "completed")
        self.assertIn("conflicts", review.episodes("Hotel Inhumans S02 [12Ew0]", files)[1])
        self.assertEqual(review.season_identity("Hotel Inhumans Special", 2)[2], set())
        self.assertEqual(review.season_identity("Hotel Inhumans, Special", 2)[2], set())

    def test_followup_blocks_cross_root_alias_before_gap_search(self):
        scope = Path("/anime/Hotel Inhumans S02 [1of13Ew0]")
        other = Path("/staging/Other Name S02 [2-2of_w0]")
        rows = [dict(active="yes", mapping_type="alias_append", alias="Intermediate",
                     canonical_title="Hotel Inhumans", season="02"),
                dict(active="yes", mapping_type="alias_append", alias="Other Name",
                     canonical_title="Intermediate", season="2")]
        files = [Path("Hotel.Inhumans.S02E01.mkv")]
        with patch.object(review.sorter, "manual_alias_rows", return_value=rows):
            result = review.episodes(scope.name, files, self.fail, scope,
                                     lambda keys: [scope, other] if "othername" in keys else [scope])
            self.assertEqual(result[0], "review")
            self.assertIn(str(other), result[1])
            self.assertNotIn("Unqueued", result[1])
            result = review.episodes(scope.name, files, lambda: [], scope,
                                     lambda keys: [scope, Path("/staging/Other Name S01 [2Ew0]")])
            self.assertIn("Unqueued: 2", result[1])
            self.assertEqual(review.episodes(scope.name, files, self.fail, scope,
                                            lambda keys: [other])[0], "deferred")

    def test_post_move_gap_reasons_use_live_owners(self):
        files = [Path("Show.S01E01.mkv")]
        queue = [dict(name="Series.S01E02.mkv", state="downloading"),
                 dict(name="Show.S01E03.mkv", state="stalledDL", last_activity=1, added_on=1, progress=.2)]
        state, reason = review.episodes("Show, Series S01 [1of4Ew0]", files, lambda: queue)
        self.assertEqual(state, "review")
        self.assertIn("Unqueued: 4", reason)
        self.assertIn("qB: 2,3", reason)
        self.assertIn("stalled 7d: 3", reason)
        queue.append(dict(name="Show Season 1 Complete"))
        self.assertIn("ambiguous", review.episodes("Show, Series S01 [1of4Ew0]", files, lambda: queue)[1])
        self.assertEqual(review.episodes("Show S01 [1Ew0]", files, self.fail)[0], "completed")

    def test_mixed_groups_use_the_folder_alias_not_the_release_tag(self):
        alias = "Shinja Zero no Megami-sama to Hajimeru Isekai Kouryaku"
        title = alias + ", Full Clearing Another World under a Goddess with Zero Believers S01 2026 [12Ew0]=check"
        files = [Path(f"[ASW] {alias} - {n:02} [1080p HEVC][D30965EE].mkv") for n in range(1, 13)]
        files[7] = Path(f"[SubsPlease] {alias} - 08v2 (480p) [CD4DA062].mkv")
        self.assertEqual(review.episodes(title, files)[0], "completed")
        self.assertIn("8", review.episodes(title, files[:7] + files[8:])[1])

    def test_unrelated_and_ambiguous_files_never_prove_coverage(self):
        for stem in ("Lanterns.S01E01", "Tougen.Anki.S01E01-02", "Tougen.Anki.S01E01E02",
                     "Tougen.Anki.S01E01.5", "Tougen Anki - Omake - 01", "Tougen Anki - 01-02"):
            with self.subTest(stem=stem):
                self.assertEqual(review.episodes("Tougen Anki S01 [1Ew0]", [Path(stem + ".mkv")])[0], "review")
        self.assertEqual(review.episodes("Link Click S03 [1Ew0]", [Path("[SubsPlease] Link Click - 01.mkv")])[0], "review")

    def test_non_latin_titles_do_not_collapse_to_the_same_year(self):
        title = "未来 2026 S01 [1Ew0]"
        self.assertEqual(review.episodes(title, [Path("昨日.2026.S01E01.mkv")])[0], "review")
        self.assertEqual(review.episodes(title, [Path("未来.2026.S01E01.mkv")])[0], "completed")

    def test_absolute_s01_mislabel_and_ambiguous_extra(self):
        label = "Black Clover S01 [183Ew0]"
        self.assertIn("Ambiguous", review.episodes(label, [Path("Black.Clover.S01E183.mkv")])[1])
        self.assertEqual(review.episodes("Example S01 [1Ew0]", [Path("Example - 01 (Omake).mkv")])[0], "review")

    def test_absolute_numbers_and_conflicting_total(self):
        files = [Path(f"[SubsPlease] Tensei Kizoku - {n}.mkv") for n in range(25, 37)]
        files[0] = Path("[Judas] Tensei Kizoku - S03E25.mkv")
        self.assertEqual(review.episodes("Tensei Kizoku S03 [12of_w0]", files)[0], "completed")
        self.assertEqual(review.episodes("Tensei Kizoku S01 [12Ew0]", files)[0], "review")
        files = [Path(f"Superman.and.Lois.S01E{n:02}.mkv") for n in range(1, 15)]
        self.assertIn("15", review.episodes("Superman & Lois S01 [14Ew0]", files)[1])

    def test_gap_is_not_an_episode_count_or_download_authorization(self):
        files = [Path(f"Example.S02E{ep:02}.mkv") for ep in (2, 2, 4)]
        state, detail = review.episodes("Example S02 [2-2,4of5Ew0]", files)
        self.assertEqual(state, "review")
        self.assertIn("1,3,5", detail)
        self.assertEqual(review.episodes("Example S01 [4Ew0]", files)[0], "review")
        self.assertEqual(review.episodes("Example S02 [4of_w0]", files)[0], "review")
        self.assertEqual(review.episodes("Example S02 [4Ew0]", [Path("Example.S02E01-04.mkv")])[0], "review")

    def test_hardsub_receipt_requires_current_content_and_visual_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "PinnedPaths") as pins:
            root = Path(tmp).resolve()
            pins.return_value.__enter__.return_value.resolve.side_effect = lambda path: path
            scope = root / "Show Specials [1Ew0]"
            scope.mkdir()
            video = scope / "Special.mp4"
            video.write_bytes(b"test")
            digest = "a" * 64
            raw = review.json.dumps(dict(sha256=digest, size=4, decode_exit=0,
                                        probe={"streams": [{"codec_type": "video"}]}))
            with sqlite3.connect(root / "receipts.sqlite") as db:
                review.gate.ensure_receipt_schema(db)
                db.execute("INSERT INTO receipts VALUES (?,4,?)", (digest, raw))
                db.execute("INSERT INTO file_receipt_identities VALUES (?,?,?,?,?,?,?)",
                           (*review.gate.stat_identity(video, video.stat()), digest))
            progress = root / "progress.sqlite"
            with patch.object(review.gate, "ROOT", root), patch.object(review.subprocess, "run") as probe:
                state, old = review.review(scope, "english-subtitles")
                self.assertEqual(state, "review")
                with sqlite3.connect(progress) as db:
                    db.executescript((Path(__file__).resolve().parents[2] / "mediaops/schema.sql").read_text())
                    db.execute("INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES "
                               "(?,'english-subtitles','review',?,'old')", (str(scope), old))
                with self.assertRaises(ValueError):
                    review.record_english_hardsub(video, "b" * 64, 54)
                review.record_english_hardsub(video, digest, 54)
                plan = review.refresh_gap(progress, scope, lane="english-subtitles")
                self.assertEqual(plan["state"], "completed")
                self.assertIn("hardsub", plan["reason"])
                probe.assert_not_called()
                video.write_bytes(b"swap")
                with patch.object(review, "tracks", return_value=([], False)), self.assertRaises(ValueError):
                    review.refresh_gap(progress, scope, plan["token"], lane="english-subtitles")

    def test_exact_receipt_skips_probe(self):
        metadata = {"streams": [{"codec_type": "subtitle", "tags": {"language": "eng"}}]}
        with patch.object(review, "cached_probe", return_value=metadata), patch.object(review.subprocess, "run") as probe:
            self.assertEqual(review.subtitles(Path("/scope"), [Path(__file__)])[0], "completed")
            probe.assert_not_called()

    def test_signs_are_not_dialogue(self):
        files = [Path("Example.mkv")]
        with patch.object(review, "tracks", return_value=([{"forced": False, "title": "Signs & Songs"}], False)):
            self.assertEqual(review.subtitles(Path("/scope"), files)[0], "review")
        with patch.object(review, "tracks", return_value=([{"forced": False, "title": "Full English"}], False)):
            self.assertEqual(review.subtitles(Path("/scope"), files)[0], "completed")

    def test_standard_release_suffix_and_unknown_total(self):
        files = [Path("Example.S01E01.1080p.mkv")]
        self.assertEqual(review.episodes("Example S01 [1Ew0]", files)[0], "completed")
        self.assertEqual(review.episodes("Example S01 [1of_w0]", files)[0], "review")


if __name__ == "__main__":
    unittest.main()

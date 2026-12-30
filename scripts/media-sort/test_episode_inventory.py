from pathlib import Path
import unittest
from unittest.mock import patch

from episode_inventory import alias_index, inspect_season, report_rows, stalled
from review_indexed_scope import episodes, member_number


class InventoryTest(unittest.TestCase):
    def test_maxton_hall_split_languages_share_episode_ownership(self):
        import sort_finished_qbt_current as sorter
        root = sorter.ws_root_for(None)
        en = root / "Maxton Hall The World Between Us S02 [5-6of_w0]"
        de = root / "Maxton Hall Die Welt zwischen uns S02 [4-4of_w0]"
        third = root / "Maxton Hall The World Between Us, Maxton Hall Die Welt zwischen uns S03 2026 [2of6Ew0]"
        files = {
            en: [en / f"Maxton.Hall.The.World.Between.Us.S02E{ep:02}.mkv" for ep in (5, 6)],
            de: [de / "Maxton.Hall.Die.Welt.zwischen.uns.S02E04.Secrets.mkv"],
        }
        for scope, peer in ((de, en), (en, de)):
            row = inspect_season(scope, files[scope], [], [scope, peer, third], [], 0, video_reader=files.get)
            self.assertEqual(row["state"], "overlap")
            self.assertEqual(row["others"], [str(peer)])
            self.assertEqual(row["coverage"]["unseen"], [1, 2, 3])
            source = files[scope][0]
            rule = sorter.rule_for(None, {"name": source.name}, root / source.name)
            self.assertEqual(rule.total, 6)
            self.assertIn(peer.name.split(" S02")[0], rule.aliases)
        with patch.object(sorter, "matching_dirs", side_effect=lambda folder, *a, **kw:
                          [en, de] if folder == root else []), patch.object(
                sorter, "episode_set", side_effect=lambda p, *a: {5, 6} if p == en else {4}), patch.object(
                sorter, "library_video_count", return_value=1):
            target, _, old, owned, peers = sorter.destination_for(rule, root / source.name)
        self.assertEqual((old, owned, peers), (en, {4, 5, 6}, [de]))
        self.assertEqual(target, root / "Maxton Hall The World Between Us, Maxton Hall Die Welt zwischen uns S02 [4-6of6Ew0]")
        queued = [{"name": "Maxton Hall Die Welt zwischen uns S03E06 Checkmate", "progress": 1}]
        lone = root / "Maxton Hall The World Between Us S03 [5of_w0]"
        members = [lone / f"Maxton.Hall.The.World.Between.Us.S03E{ep:02}.mkv" for ep in range(1, 6)]
        row = inspect_season(lone, members, queued, [lone, de], [], 0)
        self.assertEqual((row["queued"], row["missing"]), ([6], []))

    def test_savanaclaw_release_window(self):
        from datetime import datetime
        scope = Path("/staging/Disney Twisted-Wonderland The Animation S02 [2of_w0]")
        files = [scope / f"Disney.Twisted-Wonderland.The.Animation.S02E{ep:02}.1080p.DSNP.mkv"
                 for ep in (1, 2)]
        for date, released in (("2026-12-31", 2), ("2027-01-06", 2), ("2027-01-07", 3),
                               ("2027-02-10", 7), ("2027-02-11", 8)):
            now = datetime.fromisoformat(date + "T00:00:00+00:00").timestamp()
            row = inspect_season(scope, files, [], [scope], [], now)
            self.assertEqual(row["known"], 8)
            self.assertEqual(row.get("release_review", []), list(range(released + 1, 9)))
            self.assertEqual(row["missing"], list(range(3, released + 1)))
            with patch("review_indexed_scope.time.time", return_value=now):
                calls = []
                episodes(scope.name, files, lambda: [],
                         on_gaps=lambda *a, **kw: calls.append((a[-1], kw.get("excluded", set()))))
                self.assertEqual(calls, [(set(row["missing"]), set(row.get("release_review", [])))])

    def test_wentworth_spinoff_release_window_and_alias_ownership(self):
        import sort_finished_qbt_current as sorter
        root = sorter.ws_root_for(None)
        scope = root / "Wentworth Prison Beyond Bars S01 [3of_w0]"
        files = [scope / f"Wentworth.Prison.Beyond.Bars.S01E{n:02}.mkv" for n in range(1, 4)]
        now = 1798588800  # 2026-12-30 UTC
        row = inspect_season(scope, files, [], [scope], [], now)
        self.assertEqual((row["known"], row["missing"], row.get("release_review")), (6, [4], [5, 6]))
        name = "Wentworth.Halfway.Home.S01E04.720p.mkv"
        queue = [dict(name=name, progress=1)]
        row = inspect_season(scope, files, queue, [scope], [], now)
        self.assertEqual((row["queued"], row["missing"]), ([4], []))
        rule = sorter.rule_for(None, {"name": name}, root / name)
        self.assertIn("Wentworth Prison Beyond Bars", rule.aliases)
        self.assertEqual(rule.total, 6)
        with patch("review_indexed_scope.time.time", return_value=now):
            calls = []
            episodes(scope.name, files, lambda: [], on_gaps=lambda *a, **kw: calls.append(a[-1]))
            self.assertEqual(calls, [{4}])
        row = inspect_season(scope, files, [], [scope], [], now + 14 * 86400)
        self.assertEqual(row["missing"], [4, 5, 6])
        self.assertNotIn(("wentworth", 1), sorter.EXACT_WESTERN_TOTALS)

    def test_korean_dramas_in_western_staging_with_single_releases(self):
        import sort_finished_qbt_current as sorter
        root = sorter.ws_root_for(None)
        for name, total, gap, suffix in (
            ("We Are All Trying Here", 12, 3, " 2026 1080p NF WEB-DL AAC2 0 H 264-HHWEB"),
            ("Boyfriend on Demand", 10, 9, ".720p.HEVC.x265-MeGusta"),
        ):
            with self.subTest(name=name):
                scope = root / f"{name} S01 [1of_w0]"
                files = [scope / f"{name}.S01E{n:02}.mkv" for n in range(1, total + 1) if n != gap]
                peer = root / f"{name} S01E{gap:02}{suffix}"
                row = inspect_season(scope, files, [], [scope, peer], [], 0)
                self.assertEqual((row["known"], row["missing"], row["release_review"]), (total, [], [gap]))
                source = peer / (peer.name + ".mkv")
                rule = sorter.rule_for(None, {"name": peer.name}, source)
                self.assertEqual((rule.root, rule.episode, rule.total), (sorter.EASTERN_STAGING, gap, total))
                with patch.object(sorter, "matching_dirs", return_value=[]), patch.object(
                    sorter, "indexed_children", return_value=[{"path": str(scope), "is_dir": 1}]
                ), patch.object(sorter, "indexed_videos", return_value=[{"path": str(files[0])}]):
                    with self.assertRaisesRegex(ValueError, "eastern reconciliation"):
                        sorter.destination_for(rule, source)

    def test_single_release_veto_requires_matching_video_for_coverage(self):
        scope = Path("Love Island USA S08 [1-27,29-36of_w0]")
        files = [scope / f"Love.Island.USA.S08E{n:02}.720p.mkv"
                 for n in range(1, 37) if n != 28]
        release = Path("Love.Island.US.S08E28.720p.HEVC.x265-MeGusta")
        other = Path("Love.Island.US.S07E28.720p.HEVC.x265-MeGusta")
        peer = Path("Love Island US S08 [2-2of_w0]")

        def review(members):
            return inspect_season(scope, files, [], [scope, release, other, peer], [], 0,
                                  video_reader=lambda path: [peer / "Love.Island.US.S08E02.mkv"]
                                  if path == peer else members)

        row = review([release / (release.name + ".mkv")])
        self.assertEqual(set(row["others"]), {str(release), str(peer)})
        self.assertEqual(row["coverage"]["unseen"], [])
        for members in ([], [release / "Love.Island.US.S08E27.mkv"],
                        [release / "Other.S08E28.mkv"]):
            row = review(members)
            self.assertEqual(row["state"], "overlap")
            self.assertNotIn("coverage", row)

    def test_single_release_does_not_block_unrelated_recovery(self):
        scope = Path("Love Island USA S08 [1,3-27,29-36of_w0]")
        files = [scope / f"Love.Island.USA.S08E{n:02}.720p.mkv"
                 for n in range(1, 37) if n not in (2, 28)]
        folders = [scope, Path("Love.Island.US.S08E28.720p.HEVC.x265-MeGusta"),
                   Path("Love.Island.US.S08E09.720p.HEVC.x265-MeGusta")]
        row = inspect_season(scope, files, [], folders, [], 0, video_reader=lambda path: [])
        self.assertEqual(row.get("missing"), [2])
        self.assertEqual(row["release_review"], [28])
        recover = []
        with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
            episodes(scope.name, files, lambda: [], scope, lambda keys: folders,
                     on_gaps=lambda *args, **kw: recover.extend(args[-1]))
        self.assertEqual(recover, [2])

    def test_love_island_us_and_usa_share_season_eight_only(self):
        from review_indexed_scope import season_identity
        scope = Path("Love Island US S08 [1,3-27,29-36of_w0]")
        files = [scope / f"Love.Island.US.S08E{n:02}.720p.mkv"
                 for n in range(1, 37) if n not in (2, 28)]
        queue = [{"name": "Love Island USA S08E02 720p"},
                 {"name": "Love Island Australia S08E28 720p"}]
        row = inspect_season(scope, files, queue, [], [], 0)
        self.assertEqual((row["known"], row["queued"], row["missing"]), (36, [2], [28]))
        self.assertIn("loveislandus", season_identity("Love Island USA", 8)[0])
        self.assertNotIn("loveislandus", season_identity("Love Island Australia", 8)[0])
        self.assertNotIn(36, season_identity("Love Island US", 7)[2])

    def test_president_curtis_cartoon_gap_and_legacy_staging(self):
        import sort_finished_qbt_current as sorter
        root = sorter.ws_root_for(None)
        scope = root / "President Curtis S01 [-3,5-10of_w0]"
        files = [scope / f"President.Curtis.S01E{n:02}.720p.HEVC.x265-MeGusta.mkv"
                 for n in range(1, 11) if n != 4]
        files += [scope / f"President.Curtis.S01E{n:02}.1080p.mkv" for n in (7, 8, 10)]
        row = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual((row["known"], row["missing"], row["repeated"]), (10, [4], [7, 8, 10]))
        source = root / "President.Curtis.S01E04.720p.HEVC.x265-MeGusta.mkv"
        rule = sorter.rule_for(None, {"name": "President Curtis S01E04 720p HEVC x265-MeGusta"}, source)
        self.assertEqual((rule.root, rule.kind, rule.episode, rule.total),
                         (sorter.ANIME_STAGING, "anime_episode", 4, 10))
        with patch.object(sorter, "matching_dirs", return_value=[]), patch.object(
            sorter, "indexed_children", return_value=[{"path": str(scope), "is_dir": 1}]
        ), patch.object(sorter, "indexed_videos", return_value=[{"path": str(files[0])}]):
            with self.assertRaisesRegex(ValueError, "cartoon reconciliation"):
                sorter.destination_for(rule, source)

    def test_hyphenated_hdtv_queue_is_not_an_episode_range(self):
        scope = Path("Anna Pigeon S01 [1,3,6-8of_w0]")
        files = [scope / f"Anna.Pigeon.S01E{n:02}.720p.mkv" for n in (1, 3, 6, 7, 8)]
        queue = [{"name": name} for name in (
            "Anna_Pigeon_S01E02-HDTV-X264-NGP", "Anna Pigeon S01E04 Hell Is Other People 720p",
            "Anna Pigeon S01E09-HDTV-X264-NGP", "Anna Pigeon S01E10-HDTV-X264-NGP.mp4",
        )]
        row = inspect_season(scope, files, queue, [], [], 0)
        self.assertEqual(row.get("queued"), [2, 4, 9, 10])
        self.assertEqual(row["missing"], [5])
        for suffix in ("-10", "-E10", "-HDTV-S01E10"):
            queue[-1] = {"name": "Anna Pigeon S01E09" + suffix}
            self.assertEqual(inspect_season(scope, files, queue, [], [], 0)["state"], "queue-review")

    def test_yozakura_complete_second_season_and_seasonless_first(self):
        scope = Path("Yozakura-san Chi no Daisakusen, Mission Yozakura Family S02 2026 [24of_w0]=check")
        peer = Path("Mission Yozakura Family, Yozakura-san Chi no Daisakusen [27Ew0]")
        first = [peer / f"S01E{n:02}-Mission.mkv" for n in range(1, 28)]
        second = [scope / f"Mission.Yozakura.Family.S02E{n:02}.1080p.mkv" for n in range(1, 25)]

        def inspect():
            return inspect_season(scope, second, [], [peer], [], 0, video_reader=lambda _: first)

        result = inspect()
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["known"], 24)
        self.assertEqual(result["owned"], list(range(1, 25)))
        first.append(peer / "S02E01-Other.mkv")
        self.assertEqual(inspect()["state"], "overlap")
        first.pop()
        second.pop()
        self.assertEqual(inspect()["state"], "overlap")
        second.append(scope / "Mission.Yozakura.Family.S02E24.mkv")
        first.pop()
        self.assertEqual(inspect()["state"], "overlap")

    def test_tokyo_revengers_prior_batch_does_not_fill_fourth_season(self):
        scope = Path("Tokyo Revengers S04 [13of_w0]=check")
        peer = Path("Tokyo Revengers [20-24of_w0]")
        files = [scope / f"[Judas] Tokyo Revengers - S04E{n:02}.mkv" for n in range(1, 13)]
        files.append(scope / "Tokyo.Revengers.S04E13.The.Picaresque.1080p.UNCENSORED.mkv")
        batch = [peer / f"[SubsPlease] Tokyo Revengers - {n} (480p) [71EE98FC].mkv" for n in range(20, 25)]

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        coverage = inspect()["coverage"]
        self.assertEqual(coverage["prior_seasons"][str(peer)], dict(season=1, owned=list(range(20, 25))))
        self.assertEqual(coverage["folders"][str(scope)], list(range(1, 14)))
        self.assertFalse(coverage["unseen"])
        self.assertFalse(coverage["repeated"])
        batch.append(peer / "Unknown - 01.mkv")
        self.assertNotIn("coverage", inspect())

    def test_golden_kamuy_absolute_archive_repeats_wilks_daughter(self):
        scope = Path("Golden Kamuy S05 [13-13of_w0]")
        peer = Path("Golden Kamuy 2018 [62Ew0]")
        files = [scope / "Golden.Kamuy.S05E13.Wilks.Daughter.1080p.AMZN.mkv"]
        batch = [peer / f"[Judas] Golden Kamuy S{1 if n <= 12 else 2} - {n:02}.mkv" for n in range(1, 25)]
        batch.extend(peer / f"[SubsPlease] Golden Kamuy - {n}v2 (480p) [F3CF408C].mkv" for n in range(25, 43))
        batch.extend(peer / f"[ASW] Golden Kamuy - {n} [1080p HEVC][35F7986B].mkv" for n in range(43, 63))

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        coverage = inspect()["coverage"]
        self.assertEqual(coverage["folders"][str(peer)], list(range(1, 14)))
        self.assertEqual(coverage["repeated"], [13])
        self.assertFalse(coverage["unseen"])
        batch[-1] = batch[-2]
        self.assertNotIn("coverage", inspect())

    def test_apothecary_absolute_batch_in_first_season_folder(self):
        peer = Path("Kusuriya no Hitorigoto S01 [60Ew0]")
        batch = [peer / f"[SubsPlease] Kusuriya no Hitorigoto - {n}v3 (480p) [B66BC7CD].mkv"
                 for n in range(49, 61)]

        def inspect(s):
            scope = Path(f"Kusuriya no Hitorigoto, The Apothecary Diaries S{s:02} 2026 [12of_w0]")
            files = [scope / f"[Trix] Kusuriya no Hitorigoto S{s:02}E{n:02} [WEBRip 1080p AV1] (Multi Subs).mkv"
                     for n in range(1, 13)]
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        row = inspect(3)
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["extent"], "first-cour")
        self.assertEqual(row["coverage"]["repeated"], list(range(1, 13)))
        self.assertEqual(row["coverage"]["unseen"], [])
        first = inspect(1)["coverage"]
        self.assertEqual(first["other_seasons"][str(peer)]["season"], 3)
        self.assertEqual(first["unseen"], list(range(13, 25)))
        self.assertFalse(first["repeated"])
        batch.pop()
        self.assertNotIn(str(peer), inspect(3).get("others", []))
        batch.append(peer / "unrelated S03E12.mkv")
        self.assertNotIn(str(peer), inspect(3).get("others", []))
        batch[:] = [peer / f"[SubsPlease] Kusuriya no Hitorigoto - {n:02} (480p) [B66BC7CD].mkv"
                    for n in range(1, 13)]
        self.assertNotIn(str(peer), inspect(3).get("others", []))

    def test_kamui_mixed_peer_never_supplies_ninja_episodes(self):
        scope = Path("KAMUI Hes Behind You, Kamui, the One Standing Behind You S01 2026 [2-2of_w0]")
        peer = Path("Kamui S01 [13of_w0]")
        files = [scope / "KAMUI.Hes.Behind.You.S01E02.1080p.mkv"]
        ninja = peer / "[Sokudo] Ninja Kamui - S01E01 v2 [1080p AV1][dual audio].mkv"
        batch = [peer / "KAMUI.Hes.Behind.You.S01E12.REPACK.1080p.mkv", ninja]

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        row = inspect()
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["total"], 12)
        self.assertEqual(row["coverage"]["folders"][str(peer)], [12])
        self.assertEqual(row["coverage"]["unassigned"], [str(ninja)])
        self.assertIn(1, row["coverage"]["unseen"])
        batch.append(peer / "[Sokudo] Ninja Kamui - S01E14 [1080p AV1][dual audio].mkv")
        self.assertNotIn("coverage", inspect())

    def test_broken_saintess_ember_does_not_fill_season_two(self):
        scope = Path("With Vengeance, Sincerely, Your Broken Saintess S02 2026 [11of12Ew0]=check")
        peer = Path("Kizu darake Seijo yori Houfuku wo Komete, With Vengeance Sincerely Your Broken Saintess [12Ew0]=shorts")
        files = [scope / f"With.Vengeance.Sincerely.Your.Broken.Saintess.S02E{n:02}.1080p.mkv" for n in range(1, 13)]
        batch = [peer / f"[EMBER] Kizu darake Seijo yori Houfuku wo Komete - {n:02}.mkv" for n in range(1, 13)]

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        row = inspect()
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["prior_seasons"][str(peer)]["owned"], list(range(1, 13)))
        self.assertEqual(row["coverage"]["repeated"], [])
        files.pop()
        self.assertEqual(inspect()["coverage"]["unseen"], [12])
        batch.pop()
        self.assertNotIn("coverage", inspect())

    def test_aoashi_first_season_is_not_second_cour(self):
        scope = Path("Ao Ashi, Aoashi S02 2026 [12of24Ew0]=check")
        peer = Path("Ao Ashi [24Ew0]")
        files = [scope / f"[ASW] Ao Ashi S2 - {n:02} [1080p HEVC].mkv" for n in range(1, 13)]
        batch = [peer / f"[ASW] Ao Ashi - {n:02}v2 [1080p HEVC].mkv" for n in range(1, 25)]

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        row = inspect()
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["prior_seasons"][str(peer)], dict(season=1, owned=list(range(1, 25))))
        self.assertEqual(row["coverage"]["extent"], "first-cour")
        self.assertEqual(row["coverage"]["repeated"], [])
        self.assertEqual(row["coverage"]["unseen"], [])
        batch.pop()
        self.assertNotIn("coverage", inspect())

    def test_tsubasa_junior_youth_requires_explicit_s2(self):
        scope = Path("Captain Tsubasa S02 [8-8of_w0]")
        peer = Path("Captain Tsubasa S02 2001 [39Ew0]")
        files = [scope / "[SubsPlease] Captain Tsubasa S2 - 08v2 (480p) [F49988BB].mkv"]
        batch = [peer / f"[ASW] Captain Tsubasa S2 - {n:02} [1080p HEVC].mkv" for n in range(1, 40)]

        def inspect():
            return inspect_season(scope, files, [], [peer], [], 0, explain=True, video_reader=lambda _: batch)

        row = inspect()
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["total"], 39)
        self.assertEqual(row["coverage"]["repeated"], [8])
        batch[0] = peer / "Captain Tsubasa - 01.mkv"
        self.assertNotIn("coverage", inspect())

    def test_absolute_last_boss_batch_checks_second_season_only(self):
        title = "Yasei no Last Boss ga Arawareta!"
        scope = Path(title + " S01 [24-24of_w0]")
        first = Path(title + " S01 2025 [12EwX]")
        second = Path(f"A Wild Last Boss Appeared!, {title} S02 2026 [12EwX]")
        files = [scope / f"[{group}] {title} - 24 (480p) [6FD5E1BF].mkv" for group in ("ASW", "SubsPlease")]
        batch = [second / f"[ASW] {title} - {n}.mkv" for n in range(13, 24)]
        batch.append(second / "[Judas] Yasei no - S02E12.mkv")

        def inspect():
            return inspect_season(scope, files, [], [first, second], [], 0, explain=True,
                                  video_reader=lambda path: batch if path == second else [])

        row = inspect()
        self.assertEqual(row.get("others"), [str(second)])
        self.assertEqual(row["coverage"]["folders"][str(second)], list(range(1, 13)))
        self.assertEqual(row["coverage"]["repeated"], [12])
        files.append(scope / f"[ASW] {title} - 01.mkv")
        self.assertNotIn("coverage", inspect())

    def test_mao_requires_both_broadcast_endpoints(self):
        scope = Path("MAO S01 [26of_w0]")
        peer = Path("MAO S01 [17-17of_w0]")
        premiere = scope / "MAO.S01E01.Nanoka.and.Mao.1080p.mkv"
        finale = scope / "MAO.S01E26.Yurakos.World.1080p.mkv"

        def inspect(files):
            return inspect_season(scope, files, [], [peer], [], 0,
                                  video_reader=lambda _: [peer / "MAO.S01E17.720p.HEVC.x265-MeGusta.mkv"])

        for endpoint in (premiere, finale):
            self.assertNotIn("coverage", inspect([endpoint]))
        row = inspect([premiere, scope / "MAO.S01E17.Maogui.mkv", finale])
        self.assertEqual(row["coverage"]["total"], 26)
        self.assertEqual(row["coverage"]["repeated"], [17])
        self.assertNotIn("missing", row)

    def test_overlap_release_sets_never_promote_or_queue(self):
        for title, season, count, extent in (
            ("Hokuto no Ken (2026)", 1, 14, "first-cour"),
            ("Tensei Shitara Slime Datta Ken", 4, 24, "published-set"),
            ("Marikowa", 1, 8, "broadcast"),
        ):
            with self.subTest(title=title):
                label = f"{title} S{season:02}"
                scope, peer = Path(label + " [1of_w0]"), Path(label + " [2of_w0]")
                def check(n):
                    return inspect_season(scope, [scope / f"{label}E01.mkv"], [], [peer], [], 0,
                                          video_reader=lambda _: [peer / f"{label}E{n:02}.mkv"])
                row = check(1)
                self.assertEqual(row["state"], "overlap")
                self.assertNotIn("missing", row)
                self.assertEqual(row["coverage"]["extent"], extent)
                self.assertEqual(row["coverage"]["total"], count)
                self.assertEqual(row["coverage"]["repeated"], [1])
                self.assertNotIn("coverage", check(count + 1))

    def test_bunny_girl_second_season_finds_only_santa_claus(self):
        title = "Rascal Does Not Dream of Bunny Girl Senpai"
        scope = Path(title + " S02 [4-4of_w0]")
        peer = Path("Seishun Buta Yarou wa Santa Claus no Yume wo Minai [13Ew0]")
        files = [peer / f"[ASW] Seishun Buta Yarou wa Santa Claus no Yume wo Minai - {n:02} [1080p HEVC][2A18F23F].mkv"
                 for n in range(1, 14)]
        others = [peer, Path(title + " S01 [13Ew0]"), Path("Rascal Does Not Dream of a Dreaming Girl [w0]")]
        staged = scope / "Rascal.Does.Not.Dream.of.Bunny.Girl.Senpai.S02E04.Champion.of.Justice.mkv"
        row = inspect_season(scope, [staged], [], others, [], 0, explain=True, video_reader=lambda _: files)
        self.assertEqual(row.get("others"), [str(peer)])
        self.assertEqual(row["coverage"]["repeated"], [4])
        self.assertEqual(row["coverage"]["unseen"], [])
        self.assertNotIn("missing", row)
        files.append(peer / "[ASW] Rascal Does Not Dream of Bunny Girl Senpai - 01.mkv")
        row = inspect_season(scope, [staged], [], others, [], 0, explain=True, video_reader=lambda _: files)
        self.assertNotIn("coverage", row)

    def test_other_way_matches_ascii_release_in_accented_folder(self):
        scope = Path("90 Day Fiancé: The Other Way S08 2026 [10of_w0]=check")
        files = [scope / f"90.Day.Fiance.The.Other.Way.S08E{n:02}.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv"
                 for n in (11, 13)]
        row = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(row.get("owned"), [11, 13], row)
        self.assertIsNone(row["total"])
        self.assertIn(12, row["missing"])

    def test_spinoff_single_does_not_veto_original_series_gaps(self):
        scope = Path("90 Day Fiance S08 [1,4,7,15of_w0]")
        files = [scope / f"90.Day.Fiance.S08E{n:02}.mkv" for n in (1, 4, 7, 15)]

        def check(name):
            return inspect_season(scope, files, [{"name": name, "hash": "owner"}], [], [], 0)

        for title in ("90 Day Fiance The Other Way", "90.Day.Fiancé.The.Other.Way"):
            row = check(title + ".S08E12.720p.HEVC.x265-MeGusta")
            self.assertEqual(row["known"], 19)
            self.assertEqual(row["missing"], [2, 3, 5, 6, *range(8, 15), *range(16, 20)])
        accented = Path("90 Day Fiancé S08 [1,4,7,15of_w0]")
        row = inspect_season(accented, [accented / f.name for f in files],
                             [{"name": "90 Day Fiance S08E19"}], [], [], 0)
        self.assertEqual(row.get("known"), 19, row)
        self.assertEqual(row["queued"], [19])
        self.assertEqual(check("90 Day Fiance S08E12")["queued"], [12])
        self.assertEqual(check("90 Day Fiance The Other Way + Original S08 Complete")["state"], "queue-review")

    def test_percent_club_original_excludes_only_explicit_au_episodes(self):
        scope = Path("The 1 Percent Club S04 [2-2,7-9,11,13-15of_w0]")
        files = [scope / f"The.1.Percent.Club.S04E{n:02}.mkv" for n in (2, 7, 8, 9, 11, 13, 14, 15)]
        queue = [{"name": "The 1 Percent Club Au S04E01 WEB-DL AAC2 0 H 264-NGP"},
                 {"name": "The 1 Percent Club AU S04E04 720p HDTV H264-JFF"}]
        row = inspect_season(scope, files, queue, [], [], 0)
        self.assertEqual(row["state"], "candidate")
        self.assertEqual(row["missing"], [1, 3, 4, 5, 6, 10, 12])
        self.assertEqual(row["known"], 15)
        queue.append({"name": "The 1 Percent Club S04E01"})
        self.assertEqual(inspect_season(scope, files, queue, [], [], 0)["queued"], [1])
        queue.append({"name": "The 1 Percent Club AU S04E04 + UK S04E04"})
        self.assertEqual(inspect_season(scope, files, queue, [], [], 0)["state"], "queue-review")

    def test_nested_first_season_alias_is_evidence_only(self):
        scope = Path("Recommendations from Iwamoto-Senpai S01 [3-10of_w0]")
        alias = "Iwamoto-senpai no Suisen"
        peer = Path(f"{alias}, Recommendations from Iwamoto-Senpai S01 2025 [12Ew0]")
        staged = [scope / "Recommendations.from.Iwamoto-Senpai.S01E10.mkv"]
        direct = peer / f"[SubsPlease] {alias} - 09 (480p) [5B65BC42].mkv"

        def inspect(folder):
            child = peer / folder / f"[SubsPlease] {alias} - 10 (480p) [8E8E9D2E].mkv"
            return inspect_season(scope, staged, [], [peer], [], 0, explain=True,
                                  video_reader=lambda _: [direct, child])

        row = inspect(f"{alias} [12of_w0]")
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["folders"][str(peer)], [9, 10])
        self.assertEqual(row["coverage"]["repeated"], [10])
        self.assertNotIn("missing", row)
        for folder in ("Other [12of_w0]", f"{alias} S02 [12of_w0]", f"{alias} [12of_w0]/Extras"):
            with self.subTest(folder=folder):
                self.assertEqual(inspect(folder)["review"]["unreadable"], [str(peer)])

    def test_batwheels_four_includes_released_tail_beyond_local_maximum(self):
        scope = Path("Batwheels S04 2026 [-2,5of_w0]=raw")
        files = [scope / f"Batwheels.S04E{n:02}.720p.HEVC.x265-MeGusta[EZTVx.to].mkv" for n in (1, 2, 5)]
        row = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(row["missing"], [3, 4, 6, 7, 8, 9])
        self.assertEqual(row["known"], 9)

    def test_staged_ranges_against_existing_seasons(self):
        for name, alias, season, first, last, archived, total in (
            ("False Memory", "False Memory", 1, 1, 7, 7, 7),
            ("Hitori no Shita - The Outcast", "Hitori no Shita", 6, 1, 26, 26, 26),
            ("Quanzhi Fashi", "Full-Time Magister", 7, 1, 12, 12, 12),
            ("Reborn as a Vending Machine I Now Wander the Dungeon", "Orejihanki", 3, 12, 12, 12, 12),
            ("Osomatsu-san", "Mr. Osomatsu", 4, 13, 13, 12, 13),
            ("Classroom of the Elite", "Youjitsu", 4, 1, 9, 16, 16),
            ("Get Jiro!", "Get Jiro", 1, 7, 10, 10, 10),
            ("Asatir 2 - Mirai no Mukashi Banashi", "Asatir 2, Mirai no Mukashi Banashi", 1, 8, 12, 13, 13),
            ("The Daily Life of the Immortal King", "The Daily Life of the Immortal King", 3, 1, 12, 12, 12),
        ):
            with self.subTest(name=name):
                scope = Path(f"{name} S{season:02} [{first}-{last}of_w0]")
                other = Path(f"{alias} S{season:02} [{archived}Ew0]")
                files = [scope / f"{name} S{season:02}E{n:02}.mkv" for n in range(first, last + 1)]
                saved = [other / f"{alias} S{season:02}E{n:02}.mkv" for n in range(1, archived + 1)]
                row = inspect_season(scope, files, [], [other], [], 0, video_reader=lambda _: saved)
                self.assertEqual(row["state"], "overlap")
                self.assertEqual(row["coverage"]["total"], total)
                self.assertEqual(row["coverage"]["repeated"], list(range(first, min(last, archived) + 1)))
                self.assertEqual(row["coverage"]["unseen"], [])
                self.assertNotIn("missing", row)

    def test_overlap_coverage_does_not_depend_on_starting_alias(self):
        for name, alias, season, total in (
            ("Hanaori-san", "Hanaori-san Still Wants To Fight In The Next Life", 1, 12),
            ("Otome Kaijuu", "Kaiju Girl Caramelise", 1, 12),
            ("How Dare You", "Cheng He Titong", 2, 24),
            ("Flaming Dodgeball Girl Danko", "Honoo no Toukyuujo Dodge Danko", 1, 12),
            ("Nigetsuri", "Always a Catch", 1, 12),
            ("Reiwa no Dara-san", "Dara-san of the Reiwa Era", 1, 13),
            ("Tetsunabe no Jan!", "Iron Wok Jan", 1, 12),
            ("Oni no Hanayome", "The Ogres Bride", 1, 12),
            ("Futsutsuka na Akujo dewa Gozaimasu ga", "Though I Am An Inept Villainess", 1, 11),
            ("Tbate", "The Beginning After the End", 2, 12),
        ):
            folders = [Path(f"{title} S{season:02} [1of_w0]") for title in (name, alias)]
            assets = {folders[0]: [folders[0] / f"[ASW] {name} S{season} - 01.mkv"],
                      folders[1]: [folders[1] / f"{alias.replace(' ', '.')}.S{season:02}E{total}.1080p.mkv"]}
            for scope in folders:
                with self.subTest(scope=scope):
                    row = inspect_season(scope, assets[scope], [], folders, [], 0,
                                         video_reader=assets.__getitem__, explain=True)
                    self.assertEqual(row["state"], "overlap")
                    self.assertEqual(row["coverage"]["unseen"], list(range(2, total)))
                    self.assertNotIn("missing", row)

    def test_focused_overlap_explains_mixed_folders_without_inferring_gaps(self):
        scope = Path("Tougen Anki S01 [1of_w0]")
        other = Path("Tougen Anki S01 [24Ew0]")
        files = [scope / "Mary the Mother Of Jesus.avi", scope / "[SubsPlease] Link Click S3 - 09.mkv"]
        peers = [other / "[Judas] Tougen Anki - S01E03.mkv"]
        row = inspect_season(scope, files, [], [other], [], 0, video_reader=lambda _: peers, explain=True)
        self.assertEqual(row["state"], "overlap")
        self.assertNotIn("coverage", row)
        self.assertNotIn("missing", row)
        self.assertEqual(row["review"]["unmatched"], sorted(map(str, files)))
        self.assertEqual(row["review"]["observed"][str(other)], [3])
        self.assertEqual(row["review"]["observed"][str(scope)], [])
        self.assertNotIn("review", inspect_season(scope, files, [], [other], [], 0, video_reader=lambda _: peers))

    def test_unverified_total_is_not_inferred_from_partial_folder_markers(self):
        scope = Path("Example Serial S01 [3-3of_w0]")
        peer = Path("Example Serial S01 [12Ew0]")
        staged = [scope / "Example.Serial.S01E03.mkv"]
        row = inspect_season(scope, staged, [], [peer], [], 0, video_reader=lambda _: [], explain=True)
        self.assertIsNone(row["review"]["known"])
        self.assertEqual(row["review"]["unreadable"], [str(peer)])
        self.assertEqual(row["review"]["observed"], {str(scope): [3]})
        self.assertNotIn("coverage", row)
        self.assertNotIn("missing", row)

    def test_jujutsu_third_season_local_and_absolute_overlap(self):
        scope = Path("Jujutsu Kaisen S03 2026 [3-4,7,11of12Ew0]=dup1.55GB=check")
        peer = Path("Jujutsu Kaisen S03 2026 [12Ew0]")
        files = [peer / f"[ASW] Jujutsu Kaisen - {n} (480p) [BEFB8139].mkv" for n in range(48, 60)]
        staged = [scope / "[EMBER] Jujutsu Kaisen S3 - 03.mkv"]
        row = inspect_season(scope, staged, [], [peer], [], 0, video_reader=lambda _: files)
        self.assertEqual(row["coverage"]["repeated"], [3])
        self.assertEqual(row["coverage"]["unseen"], [])
        for n in (47, 60):
            bad = [peer / f"Jujutsu Kaisen - {n}.mkv"]
            self.assertNotIn("coverage", inspect_season(scope, staged, [], [peer], [], 0, video_reader=lambda _: bad))

    def test_magia_original_and_fractional_special_are_not_s02_episodes(self):
        scope = Path("Magia Record S02 [8of_w0]")
        peer = Path("Magia Record S02 Puella Magi Madoka Magica Side Story 2021 [8Ew0]")
        original = Path("Magia Record, Puella Magi Madoka Magica, Magia Record: Mahou Shoujo Madoka Magica Gaiden [13Ew0]")
        special = scope / "[SubsPlease] Magia Record S2 - 07.5 (540p) [7D0923F9].mkv"
        staged = [scope / "Magia Record S2 - 07.mkv", special]
        row = inspect_season(scope, staged, [], [original, peer], [], 0,
                             video_reader=lambda p: [p / "[ASW] Magia Record S2 - 08.mkv"])
        self.assertEqual(row["others"], [str(peer)])
        self.assertEqual(row["coverage"]["unassigned"], [str(special)])
        self.assertEqual(row["coverage"]["unseen"], list(range(1, 7)))

    def test_iruma_second_season_creditless_extras_do_not_hide_coverage(self):
        scope = Path("Mairimashita! Iruma-kun S02 [21of_w0]")
        other = Path("Mairimashita! Iruma-kun S02, Welcome to Demon School! Iruma-kun [21Ew0]")
        staged = [scope / f"[SubsPlease] Mairimashita! Iruma-kun S2 - {n} (480p) [770BE1F5].mkv"
                  for n in ("01", "20v2", "21")]
        files = [other / f"[Shiniori-Raws] Mairimashita! Iruma-kun S2 - {n} (BD 1280x720 x264 10bit AAC).mp4"
                 for n in ("01", "21 END", "NCED", "NCOP")]
        dub = Path("Welcome To Demon School Iruma-kun S02 [1of_w0]")
        dubbed = dub / "Welcome.To.Demon.School.Iruma-kun.S02E01.DUBBED.720p.HEVC.x265-MeGusta.mkv"
        row = inspect_season(scope, staged, [], [other, dub], [], 0,
                             video_reader={other: files, dub: [dubbed]}.__getitem__)
        self.assertEqual(row["coverage"]["folders"][str(dub)], [1])
        self.assertEqual(row["coverage"]["repeated"], [1, 21])
        self.assertEqual(row["coverage"]["unseen"], list(range(2, 20)))
        self.assertEqual(row["coverage"]["unassigned"], list(map(str, files[2:])))
        files.append(other / "Other S2 - NCOP.mp4")
        self.assertNotIn("coverage", inspect_season(scope, staged, [], [other], [], 0, video_reader=lambda _: files))

    def test_tanmoshi_original_is_not_a_second_season_copy(self):
        name = "Tantei wa Mou, Shindeiru, The Detective Is Already Dead"
        scope = Path(f"{name}, Tanmoshi S02 2026 [12of_w0]=check")
        files = [scope / f"[ASW] Tantei wa Mou, Shindeiru. S2 - {n:02} [1080p HEVC][1E4EBBC1].mkv"
                 for n in range(1, 13)]
        row = inspect_season(scope, files, [], [Path(f"{name} [12Ew0]")], [], 0)
        self.assertEqual(row["owned"], list(range(1, 13)))
        self.assertEqual(row["missing"], [])

    def test_miraculous_distributor_numbers_are_not_story_gaps_or_duplicates(self):
        scope = Path("Miraculous Tales of Ladybug and Cat Noir S06 [1-1,3-4,6-7,9-14,17,20-26of26Ew0]=check")
        peer = Path("Miraculous Tales Of Ladybug Cat Noir S06 [19-19of_w0]")
        files = [scope / f"Miraculous.Tales.of.Ladybug.and.Cat.Noir.S06E{n:02}.720p.HEVC.x265-MeGusta.mkv"
                 for n in range(1, 27) if n not in (19, 22)]
        files += [scope / "Miraculous.Tales.Of.Ladybug.Cat.Noir.S06E22.Lady.Chaos.720p.HEVC.x265-MeGusta.mkv",
                  scope / "Miraculous.Tales.of.Ladybug.and.Cat.Noir.S06E16.Vampigami.1080p.DSNP.WEB-DL-TBK.mkv"]
        for peers in ([], [peer]):
            row = inspect_season(scope, files, [], peers, [], 0, explain=True)
            self.assertEqual(row["state"], "overlap" if peers else "numbering-review")
            self.assertEqual(row.get("others", []), [str(p) for p in peers])
            self.assertFalse({"missing", "coverage", "repeated"} & row.keys())
            self.assertEqual(row["story_order"]["files"], 26)
            self.assertIn(files[-1].name, row["story_order"]["members"])
            self.assertIn(str(scope), report_rows({str(scope): row}))
        files.append(scope / "Miraculous.Tales.of.Ladybug.and.Cat.Noir.S06E19.Lady.Chaos.720p.mkv")
        self.assertEqual(inspect_season(scope, files, [], [], [], 0)["state"], "numbering-review")

    def test_act_ii_mixed_folder_reports_both_installments_without_queueing(self):
        scope = Path("Ace of Diamond Act II S02 [1-5,25-52of_w0]")
        files = [scope / f"[HorribleSubs] Ace of Diamond Act II - {n} [480p].mkv" for n in range(25, 53)]
        files += [scope / "[ASW] Ace of Diamond Act II S2 - 23 [1080p HEVC][C75A3064].mkv",
                  scope / "[SubsPlease] Ace of Diamond Act II S2 - 23 (480p) [4DBBF998].mkv"]
        row = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(row["state"], "numbering-review")
        self.assertNotIn("missing", row)
        self.assertEqual(row["installments"]["S03"], list(range(25, 53)))
        self.assertEqual(row["installments"]["S04"], [23, 23])
        self.assertIn(str(scope), report_rows({str(scope): row}, ""))
        for extra in ("Ace of Diamond Act II S2 - 26", "Ace of Diamond Act II - 53",
                      "Ace of Diamond Act II S2 - 23.5", "Another Show - 04"):
            result = inspect_season(scope, files + [scope / (extra + ".mkv")], [], [], [], 0)
            self.assertNotIn("installments", result)

    def test_act_ii_second_season_ignores_ambiguous_folder_markers(self):
        scope = Path("Diamond no Ace, Ace of the Diamond Act II Second Season, Dia no Ace S04 2026 [22of_w0]")
        files = [scope / "[SubsPlease] Ace of Diamond Act II S2 - 21 (480p) [5B3CB6E1].mkv",
                 scope / "[Judas] Dia no Ace - S04E21.mkv",
                 scope / "Ace.of.the.Diamond.S04E22.720p.HEVC.x265-MeGusta[EZTVx.to].mkv"]
        other = Path("Diamond no Ace [1of_w0]")
        row = inspect_season(scope, files, [], [other], [], 0)
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["installments"], {"S04": [21, 21, 22]})
        self.assertNotIn("coverage", row)
        clean = Path("Ace of the Diamond Act II Second Season S04 [1of25Ew0]")
        one = clean / "Ace.of.the.Diamond.Act.II.Second.Season.S04E01.mkv"
        self.assertEqual(inspect_season(clean, [one], [], [], [], 0)["state"], "candidate")

    def test_judas_wrapper_only_supplies_overlap_evidence(self):
        scope = Path("[Judas] Bem (Season 1) [1080p][HEVC x265 10bit][Eng-Sub]")
        final = Path("Bem 2019 [12Ew0]")
        movie = Path("Bem Movie - Become Human [0-0of_w0]")
        files = [scope / f"[Judas] Bem - {n:02}.mkv" for n in range(1, 13)]
        library = [final / f"[HorribleSubs] Bem - {n:02} [360p].mkv" for n in range(1, 13)]
        row = inspect_season(scope, files, [], [final, movie], [], 0, video_reader=lambda _: library)
        self.assertEqual(row.get("others"), [str(final)])
        self.assertEqual(row["coverage"]["repeated"], list(range(1, 13)))
        self.assertEqual(inspect_season(scope, files[:-1], [], [movie], [], 0)["state"], "identity-review")
        self.assertNotIn("coverage", inspect_season(scope, files, [], [final], [], 0,
                                                   video_reader=lambda _: [final / "Bem Movie - 00.mkv"]))
        reverse = inspect_season(Path("Bem S01 [1of_w0]"), [Path("Bem S01 [1of_w0]/Bem - 01.mkv")],
                                 [], [scope], [], 0, video_reader=lambda _: files)
        self.assertEqual(reverse["state"], "overlap")

    def test_fractional_special_is_not_a_season_prefix(self):
        folder = Path("86 - Eighty Six [21of_w0]")
        special = folder / "[SubsPlease] 86 - Eighty Six - 21.5 (480p) [4171D69F].mkv"
        self.assertIsNone(member_number(special.stem, 1, {"86eightysix"}, []))
        self.assertEqual(inspect_season(folder, [special], [], [], [], 0)["state"], "identity-review")

    def test_welsh_shedar_mixed_payload_names(self):
        import sort_finished_qbt_current as sorter
        folder = Path("Aoki Denshou Welsh and Shedar, Welsh and Shedar S01 2026 [7of_w0]")
        files = [folder / f"Welsh.and.Shedar.S01E{n:02}.1080p.AMZN.mkv" for n in (*range(1, 8), 10)]
        files.extend(folder / name for name in (
            "WELSH _ SHEDAR _ Ep. 8 _ Kitty Broth.mkv",
            "WELSH _ SHEDAR _ Ep. 9 _ Applesauce.mkv",
            "[Gecko] Welsh & Shedar - S01E11 [TVER.WEB-DL 1080P AVC, AAC][93303C1C].mkv",
        ))
        row = inspect_season(folder, files, [], [], [], 0)
        self.assertEqual(row.get("missing"), [12], row)
        with patch.object(sorter, "iter_videos", return_value=files):
            for ep in (8, 9):
                self.assertEqual(sorter.episode_files(folder, 1, ep, ["Welsh & Shedar"]), [files[ep]])
                self.assertFalse(sorter.episode_files(folder, 2, ep, ["Welsh & Shedar"]))
                self.assertFalse(sorter.episode_files(folder, 1, ep, ["Other"]))
        for extra in ("WELSH _ SHEDAR _ Ep. 12 _ Trailer", "WELSH _ SHEDAR _ Ep. 8-9 _ Both"):
            self.assertIsNone(member_number(extra, 1, {"welshshedar"}, []))
        for season, aliases in ((2, {"welshshedar"}), (1, {"other"})):
            self.assertIsNone(member_number(files[8].stem, season, aliases, []))

    def test_unnumbered_dated_series_vetoes_short_title_gap_recovery(self):
        stage = Path("SANDA S01 [2-2,4-5,8-12of_w0]")
        files = [stage / f"SANDA.S01E{n:02}.720p.HEVC.x265-MeGusta.mkv"
                 for n in (2, 4, 5, 8, 9, 10, 11, 12)]
        queue = [{"name": "The Lady in the Car with Glasses and a Gun 2015"}]
        final = Path("Sanda 2025 [12Ew0]")
        row = inspect_season(stage, files, queue, [final], [], 0)
        self.assertEqual(row, {"state": "overlap", "others": [str(final)]})
        movie = Path("Sanda 2025 [w0]")
        self.assertEqual(inspect_season(stage, files, queue, [movie], [], 0)["missing"], [1, 3, 6, 7])

    def test_short_titles_do_not_claim_unrelated_releases(self):
        for title, other in (
            ("ER", "Pusher 1996 720p BluRay x264 AAC"),
            ("Elle", "Emmanuelle (2024) 1080p WEBRip"),
            ("Kin", "Aladdin and the King of Thieves 1996"),
            ("See", "[Judas] Please Excuse My Younger Brothers (Season 01)"),
            ("You", "Behind Your Touch S01E02 480p"),
            ("SANDA", "The Lady in the Car with Glasses and a Gun 2015"),
            ("From", "[Judas] Kanata kara (From Far Away) (Season 01)"),
            ("From", "[Judas] Yowaki Max Reijou (I Accepted the Bet From My Cunning Fiance) (Season 01)"),
        ):
            with self.subTest(title=title):
                folder = Path(f"{title} S01 [1of2Ew0]")
                files = [folder / f"{title}.S01E01.mkv"]
                queue = [{"name": other}]
                row = inspect_season(folder, files, queue, [], [], 0)
                self.assertEqual(row.get("missing"), [2], row)
                queue.append({"name": f"[Group] {title}.S01E02.mkv"})
                self.assertEqual(inspect_season(folder, files, queue, [], [], 0).get("queued"), [2])
                for pack in (f"{title} Season 01", f"[Group] {title}S01", f"{title}_S01_Complete",
                             f"[Judas] Other ({title}) (Season 01)", f"{title}SeasonOne"):
                    row = inspect_season(folder, files, queue + [{"name": pack}], [], [], 0)
                    self.assertEqual(row["state"], "queue-review", pack)

    def test_comma_inside_series_name_does_not_match_unrelated_queue_entries(self):
        for title, season, unrelated in (
            ("I, Jack Wright", 2, "Beyond the Gates S02E07 720p WEB h264-DiRT"),
            ("It's Florida, Man!", 3, "[Commie] Mangirl! - 05 [657DDCBE].mkv"),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} [-4,6of6Ew0]")
                files = [scope / f"{title} S{season:02}E{n:02}.mkv" for n in (1, 2, 3, 4, 6)]
                queue = [{"name": unrelated}]
                row = inspect_season(scope, files, queue, [], [], 0)
                self.assertEqual(row.get("missing"), [5], row)
                queue.append({"name": f"{title.replace(',', '')} S{season:02}E05.mkv"})
                self.assertEqual(inspect_season(scope, files, queue, [], [], 0).get("queued"), [5])

    def test_seasons_with_no_total_on_folder(self):
        for title, season, marker, end, total, gaps in (
            ("9-1-1 Nashville", 1, "-4,6-18", 18, 18, [5]),
            ("9-1-1 Lone Star", 5, "-4,6-9,11", 11, 12, [5, 10, 12]),
            ("Bad Monkey", 1, "1,3-8", 8, 10, [2, 9, 10]),
            ("Beast Games", 1, "-5,7-9", 9, 10, [6, 10]),
            ("Beast Games", 2, "-5,7-10", 10, 10, [6]),
            ("Blue Lights", 1, "4", 4, 6, [5, 6]),
            ("Blue Lights", 2, "3-4", 4, 6, [1, 2, 5, 6]),
            ("Blue Lights", 3, "-2,4-6", 6, 6, [3]),
            ("Boarders", 2, "2-3", 3, 6, [1, 4, 5, 6]),
            ("Boarders", 3, "2-6", 6, 6, [1]),
            ("Bel-Air", 3, "1,3-10", 10, 10, [2]),
            ("Black Lightning", 3, "-7,9-16", 16, 16, [8]),
            ("Boots", 1, "-3,5-8", 8, 8, [4]),
            ("Bookish", 2, "5", 5, 6, [6]),
            ("Colin from Accounts", 3, "7", 7, 8, [8]),
            ("Diarra From Detroit", 2, "7", 7, 8, [8]),
            ("GET HUGE Looksmaxxing to Death", 1, "2", 2, 3, [3]),
            ("The Trials of Karen Read", 1, "2", 2, 3, [3]),
            ("Surviving Earth", 1, "7", 7, 8, [8]),
            ("The Traitors AU", 3, "11", 11, 12, [12]),
            ("Urzila", 1, "5", 5, 6, [6]),
            ("Cobra Kai", 5, "-3,5-8", 8, 10, [4, 9, 10]),
            ("Criminal Record", 1, "-3,5,7", 7, 8, [4, 6, 8]),
            ("Criminal Record", 2, "-6,8", 8, 8, [7]),
            ("Dexter Original Sin", 1, "-6,8-9", 9, 10, [7, 10]),
            ("Doctor Odyssey", 1, "-4,6-18", 18, 18, [5]),
            ("Dope Thief", 1, "-2,4-8", 8, 8, [3]),
            ("Down Cemetery Road", 1, "-3,5-8", 8, 8, [4]),
            ("Gangs of London", 3, "2-8", 8, 8, [1]),
            ("Anna Pigeon", 1, "1,3,6-8", 8, 10, [2, 4, 5, 9, 10]),
            ("The Husband 2026", 1, "1,3-12", 12, 12, [2]),
            ("I, Jack Wright", 2, "-4,6", 6, 6, [5]),
            ("The Split Up", 1, "2-6", 6, 6, [1]),
            ("Vienna Game", 1, "-3,5", 5, 6, [4, 6]),
            ("The Are Murders", 2, "6", 6, 6, []),
            ("The Åre Murders", 2, "5", 5, 6, [6]),
            ("Åremorden", 2, "5", 5, 6, [6]),
            ("Andrew Tate: Toxic Empire", 1, "3", 3, 4, [4]),
            ("Europe's Secret Christmas Markets", 1, "1", 1, 2, [2]),
            ("Salish's 12 Games of Christmas", 1, "3", 3, 4, [4]),
            ("Rob and Romesh Vs", 9, "2-2,4", 4, 4, [1, 3]),
            ("Lucy Worsleys Keys to the Castle", 1, "3", 3, 4, [4]),
            ("The Kardashians", 8, "9", 9, 10, [10]),
            ("Maxton Hall The World Between Us, Maxton Hall Die Welt zwischen uns", 3, "4", 4, 6, [5, 6]),
            ("Maxton Hall The World Between Us", 3, "4", 4, 6, [5, 6]),
            ("Maxton Hall Die Welt zwischen uns", 3, "4", 4, 6, [5, 6]),
        ):
            with self.subTest(title=title, season=season):
                scope = Path(f"{title} S{season:02} [{marker}of_w0]")
                files = [scope / f"{title}.S{season:02}E{n:02}.720p.mkv"
                         for n in range(1, end + 1) if n not in gaps]
                row = inspect_season(scope, files, [], [], [], 0)
                self.assertEqual((row["known"], row["missing"]), (total, gaps))

    def test_year_before_season_blocks_duplicate_recovery_not_an_edition_decision(self):
        stage = Path("Agatha All Along S01 [1,3-9of_w0]")
        final = Path("Agatha All Along 2024 S01 [9Ew0]=next2watch9")
        files = [stage / f"Agatha.All.Along.S01E{n:02}.720p.WEB.x265-MiNX.mkv"
                 for n in range(1, 10) if n != 2]
        result = inspect_season(stage, files, [], [final], [], 0)
        self.assertEqual(result, dict(state="overlap", others=[str(final)]))
        self.assertFalse(member_number("Agatha All Along (2024) - S01E02", 1, {"agathaallalong"}, []))
        for other in ("Agatha All Along 2024 S02", "Agatha All Along Special 2024 S01"):
            self.assertEqual(inspect_season(stage, files, [], [Path(other)], [], 0)["missing"], [2])
        dated = [final / "Agatha All Along (2024) - S01E02.mkv"]
        self.assertEqual(inspect_season(final, dated, [], [stage], [], 0)["state"], "overlap")
        with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
            result = episodes(final.name, dated, self.fail, final,
                              lambda keys: [stage, final] if "agathaallalong" in keys else [final])
            self.assertIn("overlap", result[1])

    def test_split_blue_lights_four_is_covered_not_a_recovery_candidate(self):
        groups = {"2": [1, 2], "3-3": [3], "4-4": [4], "5-5": [5], "6-6": [6]}
        folders = {}
        for marker, numbers in groups.items():
            folder = Path(f"Blue Lights S04 [{marker}of_w0]")
            folders[folder] = [folder / f"Blue.Lights.S04E{n:02}.{size}p.mkv"
                               for n in numbers for size in (720, 1080)]
        first = next(iter(folders))
        row = inspect_season(first, folders[first], [], list(folders), [], 0, video_reader=folders.get)
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["unseen"], [])
        self.assertEqual(row["coverage"]["repeated"], list(range(1, 7)))

    def test_season_edge_gaps(self):
        for title, season, marker, total, gap in (
            ("12 12 12", 1, "7of8Ew0", 8, 8),
            ("Honey", 1, "5of6Ew0", 6, 6),
            ("The Golden Life", 1, "9of10Ew0", 10, 10),
            ("MasterChef: The Professionals", 19, "20of21Ew0", 21, 21),
            ("The Marvellous Miniature Workshop", 2, "2-10of10Ew0", 10, 1),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} 2026 [{marker}]")
                stem = title.replace(":", "").replace(" ", ".")
                files = [scope / f"{stem}.S{season:02}E{n:02}.720p.mkv"
                         for n in range(1, total + 1) if n != gap]
                row = inspect_season(scope, files, [], [], [], 0)
                self.assertEqual((row["known"], row["missing"]), (total, [gap]))

    def test_unscripted_gaps_with_duplicate_encodes(self):
        for title, season, marker, numbers, total, gaps in [
            ("100 Cooks", 1, "1,4,6-8", [1, 4, 6, 6, 7, 8], 9, [2, 3, 5, 9]),
            ("911 Did the Killer Call", 2, "-2,6-8", [1, 2, 6, 7, 8, 8], 8, [3, 4, 5]),
        ]:
            with self.subTest(title=title):
                folder = Path(f"{title} S{season:02} [{marker}of_w0]")
                stem = title.replace(" ", ".")
                files = []
                for i, n in enumerate(numbers):
                    suffix = "[EZTVx.to]" if n in numbers[:i] else ""
                    files.append(folder / f"{stem}.S{season:02}E{n:02}.720p.HEVC.x265-MeGusta{suffix}.mkv")
                row = inspect_season(folder, files, [], [], [], 0)
                self.assertEqual((row["known"], row["missing"]), (total, gaps))

    def test_head_girl_single_arrival_includes_final_gap(self):
        folder = Path("Head Girl S01 [5-5of_w0]")
        files = [folder / "Head.Girl.S01E05.720p.HEVC.x265-MeGusta[EZTVx.to].mkv"]
        row = inspect_season(folder, files, [], [], [], 0)
        self.assertEqual((row["known"], row["missing"]), (6, [1, 2, 3, 4, 6]))

    def test_single_episode_with_two_encodes_does_not_hide_edge_gaps(self):
        for title, marker, episode, gaps in (
            ("Bill's Included", "6-6", 6, [1, 2, 3, 4, 5]),
            ("Hunting Alice Bell", "1", 1, [2, 3, 4, 5, 6]),
        ):
            with self.subTest(title=title):
                folder = Path(f"{title} S01 2026 [{marker}of6Ew0]=check")
                stem = title.replace("'", "").replace(" ", ".")
                files = [folder / f"{stem}.S01E{episode:02}.{size}p.HEVC.x265-MeGusta[EZTVx.to].mkv"
                         for size in (720, 1080)]
                row = inspect_season(folder, files, [], [], [], 0)
                self.assertEqual((row["known"], row["missing"], row["repeated"]), (6, gaps, [episode]))

    def test_south_africa_reunion_is_episode_ten(self):
        def inventory(marker):
            folder = Path(f"Love Is Blind: South Africa S01 2026 [{marker}]")
            files = [folder / f"Love.is.Blind.South.Africa.S01E{n:02}.720p.mkv" for n in range(1, 9)]
            return inspect_season(folder, files, [], [], [], 0)

        self.assertEqual(inventory("8of9Ew0")["state"], "total-review")
        self.assertEqual(inventory("8of10Ew0")["missing"], [9, 10])

    def test_big_brother_us_s27_interior_gap(self):
        scope = Path("Big Brother US S27 [-35,37-39of39Ew0]=check")
        files = [scope / f"Big.Brother.US.S27E{n:02}.720p.HEVC.x265-MeGusta.mkv"
                 for n in range(1, 40) if n != 36]
        row = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual((row["known"], row["missing"]), (39, [36]))

    def test_western_episode_six_gaps(self):
        for title, season in (("The Altruists", 1), ("The Gilded Age", 4)):
            scope = Path(f"{title} S{season:02} 2026 [-5,7-8of8Ew0]=check")
            files = [scope / f"{title}.S{season:02}E{n:02}.720p.mkv" for n in range(1, 9) if n != 6]
            row = inspect_season(scope, files, [], [], [], 0)
            self.assertEqual((row["known"], row["missing"]), (8, [6]))

    def test_released_cartoon_seasons_identify_only_unowned_episodes(self):
        for title, season, total, owned in (
            ("Lil Kev", 2, 10, [1, 3, 6]),
            ("Avatar: Seven Havens", 1, 13, list(range(1, 11))),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} 2026")
                stem = title.replace(":", "").replace(" ", ".") + f".S{season:02}E"
                files = [scope / f"{stem}{n:02}.720p.HEVC.x265-MeGusta[EZTVx.to].mkv" for n in owned]
                queue = [dict(name=f"{stem}{total}.720p.HEVC.x265-MeGusta", hash="pending")]
                result = inspect_season(scope, files, queue, [], [], 0)
                self.assertEqual(result["known"], total)
                self.assertEqual(result["queued"], [total])
                self.assertEqual(result["missing"], sorted(set(range(1, total)) - set(owned)))

    def test_cross_release_overlaps_report_numbers_without_choosing_an_edition(self):
        cases = [
            ("KILL BLUE", "Kill Ao", "KILL.BLUE.S01E12.Life.Paths.1080p.mkv", 12),
            ("Thunder 3", "Thunder 3", "Thunder.3.S01E06.720p.HEVC.x265-MeGusta.mkv", 12),
            ("Tongari Boushi no Atelier", "Witch Hat Atelier",
             "[SubsPlease] Tongari Boushi no Atelier - 09 (480p) [12345678].mkv", 13),
            ("Yowayowa Sensei", "Yowayowa Sensei", "[Judas] Yowayowa Sensei - S01E01.mkv", 12),
        ]
        for name, alias, filename, total in cases:
            with self.subTest(name=name):
                stage = Path("stage") / f"{name} S01 [1of_w0]"
                final = Path("library") / f"{alias} S01 [{total}Ew0]"
                files = [final / f"[Group] {alias} - S01E{n:02}v2.mkv" for n in range(1, total + 1)]
                result = inspect_season(stage, [stage / filename], [], [final], [], 0,
                                        video_reader=lambda _: files)
                self.assertEqual(result["state"], "overlap")
                self.assertEqual(result["coverage"]["unseen"], [])
                self.assertEqual(result["coverage"]["total"], total)
                self.assertNotIn("missing", result)
                self.assertNotIn("coverage", inspect_season(
                    stage, [stage / "Other.S01E01.mkv"], [], [final], [], 0, video_reader=lambda _: files))

    def test_dandivine_batch_review_preserves_local_coverage_without_authorizing_recovery(self):
        scope = Path("Juuou Mujin Dandivine, Dandivine S01 2026 [12of_w0]")
        batch = dict(name="[Judas] Juuou Bushin Dandivine (Dandivine) (Season 01) [1080p]", hash="pack")
        files = [scope / f"[SubsPlease] Juuou Mujin Dandivine - {n:02} (480p).mkv" for n in range(1, 13)]
        for members, unseen in ((files, []), (files[:-1], [12])):
            result = inspect_season(scope, members, [batch], [], [], 0)
            self.assertEqual((result["state"], result["hash"]), ("queue-review", "pack"))
            self.assertNotIn("missing", result)
            self.assertEqual(result["local"]["known"], 12)
            self.assertEqual(result["local"]["owned"], list(range(1, len(members) + 1)))
            self.assertEqual(result["local"]["unseen"], unseen)
            self.assertIn("season", report_rows({"season": result}))
        self.assertEqual(episodes(scope.name, files)[0], "completed")

    def test_appraisal_skill_both_batches_use_absolute_episode_numbers(self):
        title = "Tensei Kizoku, Kantei Skill de Nariagaru"
        series = title + ", As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World"
        stage = Path(series + " S02 2024 [12of12Ew0]=dup4.60GB=check")
        final = Path(series + " S02 2024 [12Ew0]")
        files = [stage / f"[SubsPlease] {title} - {n}v2 (480p).mkv" for n in range(13, 25)]
        batch = [final / f"[ASW] {title} - {n} [1080p HEVC].mkv" for n in range(13, 25)]
        result = inspect_season(stage, files, [], [final], [], 0, video_reader=lambda _: batch)
        self.assertEqual(result["coverage"]["repeated"], list(range(1, 13)))
        self.assertEqual(result["coverage"]["unseen"], [])
        files[0] = stage / "[ASW] Tensei Kizoku no Isekai Boukenroku - 13 [1080p].mkv"
        self.assertNotIn("coverage", inspect_season(stage, files, [], [final], [], 0, video_reader=lambda _: batch))

    def test_sentenced_to_be_a_hero_short_release_overlaps_finale(self):
        stage = Path("Yuusha Kei, Sentenced to Be a Hero, Yuusha-kei ni Shosu S01 [12-12of_w0]")
        final = Path("Yuusha-kei ni Shosu S01 Choubatsu Yuusha 9004-tai Keimu, Sentenced to Be Hero [12EwE]")
        files = [stage / "[Judas] Yuusha Kei - S01E12.mkv"]
        batch = [final / f"[Trix] Sentenced to Be a Hero S01E{n:02} v2 [WEBRip 1080p AV1 Opus].mkv"
                 for n in range(1, 13)]
        result = inspect_season(stage, files, [], [final], [], 0, video_reader=lambda _: batch)
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [12])

    def test_iceblade_explicit_second_season_is_not_legacy_first(self):
        title = "Hyouken no Majutsushi ga Sekai wo Suberu"
        series = title + ", The Iceblade Sorcerer Shall Rule the World"
        first = Path(series + " [12Ew10]")
        second = Path(series + " S02 2026 [12of_w0]=check")
        files = [second / f"[Judas] Hyouken - S02E{n:02}.mkv" for n in range(1, 6)]
        files += [second / f"[SubsPlease] {title} S2 - {n:02} (480p).mkv" for n in range(6, 13)]
        result = inspect_season(second, files, [], [first], [], 0)
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["known"], 12)
        self.assertEqual(inspect_season(second, files, [], [Path(title)], [], 0)["state"], "overlap")

    def test_magus_bride_excludes_first_season_but_keeps_second_overlap(self):
        stage = Path("Mahoutsukai no Yome S02 [7-7of_w0]=missing4,5,6")
        first = Path("Mahoutsukai no Yome, The Ancient Magus' Bride [24Ew0]")
        second = Path("Mahoutsukai no Yome S02, The Ancient Magus' Bride [24EwX]")
        files = [stage / "[SubsPlease] Mahoutsukai no Yome S2 - 07 (480p).mkv"]
        batch = [second / f"[ASW] Mahoutsukai no Yome S2 - {n:02} [1080p HEVC].mkv" for n in range(1, 25)]
        result = inspect_season(stage, files, [], [first, second], [], 0, video_reader=lambda _: batch)
        self.assertEqual(result["others"], [str(second)])
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [7])

    def test_princess_legacy_folder_covers_staged_dubs(self):
        stage = Path("The Fated Magical Princess Who Made Me a Princess, Mofa Gongzhu De Xiao Fannao S01 [1,12of_w0]")
        final = Path("The Fated Magical Princess, Who Made Me a Princess 2025 [16EwX]")
        files = [stage / "Mofa.Gongzhu.De.Xiao.Fannao.S01E01.Fate.Begins.to.Stir.1080p.ZHO.mkv",
                 stage / "The.Fated.Magical.Princess.Who.Made.Me.a.Princess.S01E12.Episode.12.1080p.JPN.mkv"]
        batch = [final / f"[SubsPlease] Who Made Me a Princess - {n:02}v2 (480p).mkv" for n in range(1, 17)]
        result = inspect_season(stage, files, [], [final], [], 0, video_reader=lambda _: batch)
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [1, 12])

    def test_dark_machine_ends_at_eleven_even_with_unknown_marker(self):
        folder = Path("Dark Machine: the Animation S01 2026 [11of_w0]=check")
        files = [folder / f"[SubsPlease] Dark Machine - The Animation - {n:02} (480p).mkv"
                 for n in range(1, 12)]
        files[8] = folder / "[ASW] Dark Machine - The Animation - 09 [1080p HEVC][8731998E].mkv"
        full = inspect_season(folder, files, [], [], [], 0)
        self.assertEqual(full["total"], 11)
        self.assertEqual(full["state"], "covered")
        self.assertEqual(inspect_season(folder, files[:-1], [], [], [], 0)["missing"], [11])

    def test_yuusanchi_double_episodes_count_both_in_library_and_queue(self):
        folder = Path("Yuusanchi! from Yuuhachi, Welcome to Yu-hachi's House! S01 2026 [16of_w0]")

        def pair(token):
            return folder / f"Yuusanchi.from.Yuuhachi.S01E{token}.1080p.ADN.WEB-DL.JPN.AAC2.0.H.264.MSubs-ToonsHub.mkv"

        files = [pair("01-02"), pair("05-E06")]
        queue = [{"name": pair("03-04").name}]
        result = inspect_season(folder, files, queue, [], [], 0)
        self.assertEqual(result["owned"], [1, 2, 5, 6])
        self.assertEqual(result["queued"], [3, 4])
        self.assertEqual(result["missing"], [])
        self.assertIn("qB: 3,4;", episodes(folder.name, files, lambda: queue)[1])
        self.assertEqual(episodes(folder.name, files + [pair("03-04")])[0], "review")
        for invalid in ("00-01", "01-03", "04-E03", "02-03"):
            self.assertEqual(inspect_season(folder, [pair(invalid)], [], [], [], 0)["state"],
                             "numbering-review")

    def test_alice_gear_year_alias_and_episode_zero(self):
        title = "Alice Gear Aegis Expansion"
        scope = Path(title + " S01 [0-3of_w0]")
        final = Path(title + " 2023 [12Ew0]")
        folders = [scope, final, Path(title + " S02"), Path(title + " OVA")]

        def release(folder, number):
            return folder / f"[SubsPlease] {title} - {number:02} (480p) [02BB9FB2].mkv"

        files = [release(scope, n) for n in range(4)]
        result = inspect_season(scope, files, [], folders, [], 0, video_reader=lambda folder: [
            release(folder, n) for n in range(1, 13)])
        self.assertEqual(result["others"], [str(final)])
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [1, 2, 3])
        self.assertEqual(inspect_season(scope, files[:1], [], [], [], 0)["state"], "numbering-review")
        with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
            self.assertIn(str(final), episodes(scope.name, files, self.fail, scope, lambda keys: folders)[1])

    def test_repeated_title_finds_both_gluttony_folders_not_berserk(self):
        scope = Path("Boushoku no Berserk (Boushoku no Berserk) S01 [9-9of_w0]")
        english = Path("Berserk of Gluttony S01 [12of_w0]")
        bilingual = Path("Boushoku no Berserk, Berserk of Gluttony S01 2023 [12Ew0]")
        folders = [scope, english, bilingual, Path("Berserk S01 2016 [12Ew0]"),
                   Path("Boushoku no Berserk (Special) S01"), Path("Berserk of Gluttony S02")]
        files = [scope / "[Judas] Boushoku no Berserk - S01E09.mkv"]
        result = inspect_season(scope, files, [], folders, [], 0, video_reader=lambda folder: [
            folder / f"[ASW] Boushoku no Berserk - {n:02} [1080p HEVC][AFB3A728].mkv"
            for n in range(1, 13)])
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["others"], [str(english), str(bilingual)])
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["folders"][str(scope)], [9])

    def test_kimiai_but_and_yet_aliases_veto_false_episode_one_gap(self):
        prefix = "The Dukes Son Claims He Wont Love Me "
        but = Path(prefix + "But Showers Me with Adoration S01 [2-2of_w0]")
        yet = Path("KimiAi, " + prefix + "Yet Showers Me With Adoration S01 [12of_w0]")
        final = Path("KimiAi S01 2026 [12Ew0]")
        files = {
            but: [but / (prefix.replace(" ", ".") + "But.Showers.Me.with.Adoration.S01E02.1080p.mkv")],
            yet: [yet / (prefix.replace(" ", ".") + "Yet.Showers.Me.with.Adoration.S01E03.1080p.mkv")],
            final: [final / "[ASW] Kimiai - 01 [1080p HEVC][9ED81651].mkv",
                    final / "[Judas] KimiAi - S01E02.mkv"],
        }
        def lookup(keys):
            self.assertIn("kimiai", keys)
            return [*files, Path("KimiAi S02 [1of_w0]")]
        for scope in files:
            report = inspect_season(scope, files[scope], [], list(files), [], 0,
                                    video_reader=files.__getitem__, explain=True)
            self.assertEqual(report["state"], "overlap")
            self.assertEqual(report["coverage"]["total"], 12)
            self.assertEqual(report["coverage"]["repeated"], [2])
            self.assertNotIn("missing", report)
            with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
                self.assertIn("season overlap (2)", episodes(scope.name, files[scope], self.fail, scope, lookup)[1])

    def test_bleach_arc_cross_label_veto_and_report_exclude_original_series(self):
        first = Path("Bleach- Sennen Kessen-hen, Bleach Thousand-Year Blood War S01 [43-43of_w0]")
        last = Path("Bleach - Thousand Year Blood War S17 [48of_w0]")
        original = Path("Bleach S01 [20Ew0]")
        files = {
            first: [first / "[Judas] Bleach - Thousand Year Blood War - S01E43.mkv"],
            last: [last / "[ASW] Bleach Thousand-Year Blood War - 01 Sennen Kessen Hen [1080p HEVC x265 10Bit][AAC][39CC8137].mkv",
                   last / "[EMBER] Bleach- Sennen Kessen-hen - 14.mkv",
                   last / "[SubsPlease] Bleach - Sennen Kessen Hen - 43 (480p) [8F55790C].mkv",
                   last / "Bleach.S17E50.DEATH.STRAWBERRY.720p.HEVC.x265-MeGusta[EZTVx.to].mkv"],
        }
        folders = [first, last, original]
        def inspect(scope):
            return inspect_season(scope, files[scope], [], folders, [], 0,
                                  video_reader=files.__getitem__, explain=True)
        for scope, peer in ((first, last), (last, first)):
            row = inspect(scope)
            self.assertEqual(row["others"], [str(peer)])
            self.assertEqual(row["coverage"]["total"], 50)
            self.assertEqual(row["coverage"]["folders"][str(last)], [1, 14, 43, 50])
            self.assertEqual(row["coverage"]["repeated"], [43])
            self.assertNotIn("missing", row)
            with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
                self.assertIn(str(peer), episodes(scope.name, files[scope], self.fail, scope, lambda _: folders)[1])
        for bad in ("Bleach.S01E02.mkv", "Bleach.S17E51.mkv", "Bleach - 09.mkv"):
            files[last].append(last / bad)
            self.assertNotIn("coverage", inspect(first))
            files[last].pop()

    def test_hitori_second_season_variants_and_extras_are_report_only(self):
        scope = Path("Hitori no Shita - The Outcast S02 [22-22of_w0]")
        peer = Path("Hitori no Shita S02 The Outcast [19-24Ew0]=dup6.0GB")
        staged = [scope / "[HorribleSubs] Hitori no Shita - The Outcast S2 - 22 [480p].mkv"]
        extras = [peer / "Hitori no Shita - The Outcast S2 - 00 (1280x720 HEVC2 AAC).mkv",
                  peer / "[GuodongSubs] The Outcast S2 OVA [1080p] [AB754F2A].mkv",
                  peer / "[AceAres] Hitori No Shita - The Outcast S2 – OVA 1 [B9DBC1D6].mkv"]
        files = extras + [peer / "Hitori no Shita - The Outcast S2 - 22 (1280x720 HEVC2 AAC).mkv",
                          peer / "[GuodongSubs] Hitori no Shita - EP19 (2) [2430E9D4].mkv",
                          peer / "[GuodongSubs] Hitori no Shita - EP20v2 [6D67F122].mkv"]
        def report():
            return inspect_season(scope, staged, [], [peer], [], 0,
                                  video_reader=lambda _: files, explain=True)
        row = report()
        self.assertEqual(row["coverage"]["total"], 24)
        self.assertEqual(row["coverage"]["folders"][str(peer)], [19, 20, 22])
        self.assertEqual(row["coverage"]["repeated"], [22])
        self.assertEqual(row["coverage"]["unassigned"], sorted(map(str, extras)))
        self.assertNotIn("missing", row)
        for name in ("Hitori no Shita - The Outcast S2 - 25 (1280x720 HEVC2 AAC).mkv",
                     "[GuodongSubs] Other - EP23 [AB754F2A].mkv"):
            files.append(peer / name)
            self.assertNotIn("coverage", report())
            files.pop()

    def test_umayuru_full_gate_vetoes_s03_gaps_not_original_series(self):
        full = Path("Umayuru Full Gate! S01 2026 [11of26Ew0]=check")
        third = Path("Umayuru S03 [12-13of_w0]")
        original = Path("Umayuru S01 [24Ew0]")
        folders = [full, third, original]
        for scope, other, episode in ((full, third, 11), (third, full, 12)):
            files = [scope / f"Umayuru.S03E{episode}.1080p.YT.mkv"]
            result = inspect_season(scope, files, [], folders, [], 0)
            self.assertEqual(result, {"state": "overlap", "others": [str(other)]})
            with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
                def lookup(keys):
                    self.assertTrue({"umayuru", "umayurufullgate"} <= keys)
                    return folders
                self.assertIn(str(other), episodes(scope.name, files, self.fail, scope, lookup)[1])
        self.assertNotIn("others", inspect_season(original, [original / "Umayuru - 01.mkv"],
                                                  [], folders, [], 0))

    def test_umayuru_mixed_release_labels_report_only_observed_episodes(self):
        full = Path("Umayuru Full Gate! S01 2026 [11of26Ew0]=check")
        third = Path("Umayuru S03 [12-13of_w0]")
        files = {
            full: [full / "[Bird] Umayuru - Full Gate! - 01v2 (1080p) [B51C7612].mkv",
                   full / "Umayuru.S03E04.Halloween.Preparations.1080p.YT.mkv"],
            third: [third / "Umayuru.S03E12.A.Blizzard.of.Fun.1080p.YT.mkv"],
        }
        def inspect(scope):
            return inspect_season(scope, files[scope], [], list(files), [], 0,
                                  video_reader=files.__getitem__, explain=True)
        for scope in files:
            row = inspect(scope)
            self.assertEqual(row["coverage"]["total"], 26)
            self.assertEqual(row["coverage"]["folders"], {str(full): [1, 4], str(third): [12]})
            self.assertNotIn("missing", row)
        for name in ("Umayuru.S01E05.mkv", "Umayuru - 05.mkv", "Umayuru.S03E27.mkv"):
            files[third] = [third / name]
            self.assertNotIn("coverage", inspect(full))

    def test_mangirl_recovers_finale_without_counting_ova(self):
        scope = Path("Mangirl! S01 [12-12of_w0]")
        ova = Path("Mangirl!: Asobu Henshuu Girl [14-14of_w0]")
        files = [scope / "[Commie] Mangirl! - 12 [0F3FB617].mkv"]
        result = inspect_season(scope, files, [], [scope, ova], [], 0)
        self.assertEqual(result["known"], 13)
        self.assertEqual(result["missing"], [*range(1, 12), 13])
        self.assertEqual(episodes(ova.name, [ova / "Mangirl! - 14 - OVA.mp4"])[0], "review")

    def test_nikko_arc_local_season_one_overlaps_series_season_two_only(self):
        arc = "Tougen Anki - Nikko Kegon no Taki-hen"
        scope = Path(arc + " S01 [11-11of_w0]")
        main = Path("Tougen Anki S01 [1of_w0]")
        final = Path("Tougen Anki Nikko Kegon no Taki-hen, Tougen Anki Nikko Kegon Falls Arc S02 2026 [12Ew0]")
        folders = [scope, main, final, Path(arc + " S03 [1of_w0]")]
        files = [scope / f"[SubsPlease] {arc} - 11 (480p) [1829C576].mkv"]
        self.assertEqual(inspect_season(scope, files, [], folders, [], 0, video_reader=lambda _: []),
                         {"state": "overlap", "others": [str(final)]})
        files.append(scope / f"[ASW] {arc} - 11 [1080p HEVC][F672B5DC].mkv")
        batch = [final / f"[SubsPlease] {arc} - {n:02} (480p) [1829C576].mkv" for n in range(1, 13)]
        row = inspect_season(scope, files, [], folders, [], 0, video_reader=lambda _: batch)
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["others"], [str(final)])
        self.assertEqual(row["coverage"]["extent"], "announced")
        self.assertEqual(row["coverage"]["repeated"], [11])
        self.assertEqual(row["coverage"]["unseen"], list(range(13, 25)))
        self.assertNotIn("missing", row)
        with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
            result = episodes(scope.name, files, self.fail, scope, lambda keys: folders)
        self.assertIn(str(final), result[1])
        self.assertNotIn("others", inspect_season(main, [main / "Tougen Anki - 01.mkv"],
                                                  [], folders, [], 0))

    def test_shorts_can_live_in_main_folder_but_do_not_fill_main_gaps(self):
        title = "Dark Summoner to Dekiteiru"
        main = Path(title + ", I'm Dating a Dark Summoner S01 2026 [12of_w0]=check")
        shorts = Path(title + " - Omake Shorts S01 [7-8of_w0]")
        def short(number):
            return f"[SubsPlease] {title} - Omake Shorts - {number:02} (480p) [9585C937].mkv"

        files = [shorts / short(i) for i in (7, 8)]
        result = inspect_season(shorts, files, [], [main, shorts], [], 0)
        self.assertEqual(result, {"state": "overlap", "others": [str(main)]})
        def lookup(keys):
            return [shorts, main] if "darksummonertodekiteiru" in keys else [shorts]

        with patch("review_indexed_scope.sorter.manual_alias_rows", return_value=[]):
            self.assertIn("overlap", episodes(shorts.name, files, self.fail, shorts, lookup)[1])
        regular = [main / short(1), main / (title + " - 02.mkv")]
        result = inspect_season(main, regular, [], [main, shorts], [], 0)
        self.assertEqual(result["owned"], [2])
        self.assertEqual(result["missing"], [1])
        self.assertNotIn("owned", inspect_season(main, regular[:1], [], [main], [], 0))

    def test_unnumbered_honor_spinoff_does_not_match_irregular(self):
        scope = Path("Mahouka Koukou no Yuutousei [13of_w0]")
        files = [scope / f"[SubsPlease] Mahouka Koukou no Yuutousei - {n:02} (540p).mkv"
                 for n in range(1, 14)]
        row = inspect_season(scope, files, [], [Path("Mahouka Koukou no Rettousei S01 [26Ew0]")], [], 0)
        self.assertEqual((row["state"], row["known"]), ("covered", 13))

    def test_overlap_coverage_for_legacy_season_folders(self):
        for name, episode, folder, member, number, total in (
            ("Jashin-chan Dropkick X", "[SubsPlease] Jashin-chan Dropkick X - 07 (480p)",
             "Jashin-chan Dropkick X, Dropkick on My Devil!!! X", "[ASW] Jashin-chan Dropkick X - 07v2", 7, 12),
            ("Nanatsu no Maken ga Shihai suru", "[ASW] Nanatsu no Maken ga Shihai suru - 11",
             "Reign of the Seven Spellblades S01", "[Judas] Nanatsuma - S01E11v2", 11, 15),
            ("World Witches Hasshin Shimasu!", "[SubsPlease] World Witches Hasshin Shimasu! - 03",
             "World Witches Hasshin Shimasu!, World Witches Take Off!",
             "[92 Impatient Eilas & Miyafuji] World Witches Hasshin Shimasu! - 03 [1080p]", 3, 12),
            ("Hortensia Saga", "Hortensia Saga - 03", "Hortensia Saga 2021 S01",
             "S01E03-Repose of Souls ~To the Quarantined Village~ [4F51225B]", 3, 12),
            ("Heion Sedai no Idaten-tachi", "Heion Sedai no Idaten-tachi - 01",
             "Heion Sedai no Idaten-tachi S01 2021 The Idaten Deities Know Only Peace",
             "S01E01-Peacetime [A36EFB96]", 1, 11),
            ("Human Bug Daigaku S01", "Human Bug Daigaku - 07", "Human Bug Daigaku, The Human Crazy University",
             "Human Bug Daigaku - 07v2 (480p) [057DE642]", 7, 12),
            ("Isekai Nonbiri Nouka S02", "Isekai Nonbiri Nouka S2 - 06", "Isekai Nonbiri Nouka S02 Farming Life in Another World",
             "Isekai Nonbiri Nouka S2 - 06v2 (480p) [784DE375]", 6, 12),
        ):
            with self.subTest(name=name):
                scope = Path(name + " [1of_w0]")
                other = Path(folder + " [12Ew0]")
                def inspect(stem):
                    return inspect_season(scope, [scope / (episode + ".mkv")], [], [other], [], 0,
                                          video_reader=lambda p: [p / (stem + ".mkv")])
                result = inspect(member)
                self.assertEqual(result["coverage"]["total"], total)
                self.assertEqual(result["coverage"]["repeated"], [number])
                self.assertNotIn("coverage", inspect("S02E01-Another Season [12345678]"))
                self.assertNotIn("coverage", inspect("S01E01-E02 [12345678]"))

    def test_library_aliases_veto_recovery_without_assuming_edition_equivalence(self):
        for staged, member, existing in (
            ("003 - Seven Mortal Sins S01 [3-3of_w0]", "003 - Seven Mortal Sins - S01E03.mkv",
             "Sin Nanatsu no Taizai, Seven Mortal Sins S01 2017 [12E+1SPw0]"),
            ("Hitori no Shita - The Outcast S02 [22-22of_w0]", "Hitori no Shita - The Outcast S2 - 22.mkv",
             "Hitori no Shita S02 The Outcast S02 [24Ew0]=dup4.4GB"),
            ("Hitori no Shita - The Outcast S02 [22-22of_w0]", "Hitori no Shita - The Outcast S2 - 22.mkv",
             "Hitori No Shita S02 The Outcast + 2OVA [24Ew0]"),
        ):
            with self.subTest(staged=staged):
                scope = Path(staged)
                result = inspect_season(scope, [scope / member], [], [Path(existing)], [], 0,
                                        video_reader=lambda _: [])
                self.assertEqual(result, {"state": "overlap", "others": [existing]})
                if existing.count("S02") == 2:
                    conflict = Path(existing.replace("Outcast S02", "Outcast S03"))
                    result = inspect_season(scope, [scope / member], [], [conflict], [], 0)
                    self.assertNotIn("others", result)

    def test_unseparated_bilingual_library_name_blocks_duplicate_recovery(self):
        scope = Path("Go For It Nakamura-kun S01 [13of_w0]")
        other = Path("Ganbare! Nakamura-kun!! Go For It Nakamura-kun [13Ew0]")
        files = [other / f"[ASW] Ganbare! Nakamura-kun!! - {n:02} [1080p HEVC].mkv"
                 for n in range(1, 14)]
        staged = [scope / "Go.For.It.Nakamura-kun.S01E13.1080p.mkv"]
        result = inspect_season(scope, staged, [], [other], [], 0, video_reader=lambda _: files)
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["coverage"]["repeated"], [13])
        self.assertEqual(result["coverage"]["unseen"], [])

    def test_year_only_completed_folder_prevents_false_mogura_gaps(self):
        scope = Path("Dekin no Mogura The Earthbound Mole S01 [11-12of_w0]")
        other = Path("Dekin no Mogura 2025 [12Ew0]")
        files = [other / f"[EMBER] Dekin no Mogura - {n:02}.mkv" for n in range(1, 13)]
        staged = [scope / f"Dekin.no.Mogura.The.Earthbound.Mole.S01E{n}.1080p.mkv" for n in (11, 12)]
        result = inspect_season(scope, staged, [], [other], [], 0, video_reader=lambda _: files)
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["coverage"]["repeated"], [11, 12])
        self.assertEqual(result["coverage"]["unseen"], [])

    def test_single_folder_repeats_do_not_fill_a_gap(self):
        scope = Path("GHOST CONCERT missing Songs S01 [12of_w0]")
        files = [scope / f"[Trix] Ghost Concert Missing Songs S01E{ep:02}.mkv" for ep in range(1, 13)]
        alternate = scope / "[SubsPlease] Ghost Concert - missing Songs - 09 (480p).mkv"
        for members, missing in ((files, []), (files[:-1], [12])):
            result = inspect_season(scope, members + [alternate], [], [], [], 0)
            self.assertEqual(result["missing"], missing)
            self.assertEqual(result["repeated"], [9])
            self.assertIn(scope, report_rows({scope: result}))

    def test_legacy_batch_tags_cannot_hide_an_existing_season(self):
        scope = Path("Clevatess S02 [13of_w0]")
        other = Path("Majuu no Ou to Akago to Shikabane no Yuusha (Clevatess) "
                     "(Season 02) [1080p][HEVC S02 [13Ew0]")
        files = [other / f"[Judas] Clevatess - S02E{ep:02}v2.mkv" for ep in range(1, 14)]
        local = [scope / f"[SubsPlease] Clevatess S2 - {ep:02} (480p).mkv" for ep in range(1, 14)]
        conflict = Path(str(other).replace("Season 02", "Season 01"))
        result = inspect_season(scope, local, [], [other, conflict], [], 0, video_reader=lambda _: files)
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["others"], [str(other)])
        self.assertEqual(result["coverage"]["repeated"], list(range(1, 14)))

    def test_overlap_records_numbers_without_combining_editions(self):
        for title, alias, season, total, ep in (
            ("B-Project", "B-Project", 3, 12, 7),
            ("Akane-banashi", "Akane-banashi", 1, 12, 5),
            ("BLACK TORCH", "Black Torch", 1, 12, 10),
            ("Rent-a-Girlfriend", "Rent-a-Girlfriend", 5, 12, 2),
            ("Saga of Tanya the Evil", "Youjo Senki", 2, 12, 9),
            ("Draw This Then Die", "Kore Kaite Shine", 1, 12, 9),
            ("Rock is a Ladys Modesty", "Rock is a Ladys Modesty", 1, 13, 13),
            ("Cardfight!! Vanguard will+Dress", "Cardfight!! Vanguard will+Dress", 3, 13, 7),
            ("Daemons of the Shadow Realm", "Yomi no Tsugai", 1, 24, 22),
            ("Chained Soldier", "Mato Seihei no Slave", 2, 12, 9),
            ("Jaadugar A Witch in Mongolia", "Jaadugar", 1, 12, 11),
            ("Kami no Tou", "Tower of God", 2, 26, 15),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} [{ep}-{ep}of_w0]")
                other = Path(f"{alias} S{season:02} [{total}Ew0]=unc")
                files = [other / f"[ASW] {alias} S{season} - {n:02} [1080p HEVC].mkv"
                         for n in range(1, total + 1)]
                staged = scope / f"{title}.S{season:02}E{ep:02}.1080p.WEB-DL.mkv"
                result = inspect_season(scope, [staged], [], [other], [], 0, video_reader=lambda _: files)
                self.assertEqual(result["state"], "overlap")
                self.assertEqual(result["coverage"]["unseen"], [])
                self.assertEqual(result["coverage"]["repeated"], [ep])
                self.assertEqual(result["coverage"]["folders"][str(scope)], [ep])

    def test_apothecary_s02_overlap_requires_consistent_absolute_numbers(self):
        scope = Path("/new/Kusuriya no Hitorigoto, The Apothecary Diaries S02 2025 [24EwX]=dup")
        other = Path("/final/Kusuriya no Hitorigoto, The Apothecary Diaries S02 2025 [24EwX]")
        staged = [scope / "S02E01 - [SubsPlease] Kusuriya no Hitorigoto - 25v2 (480p) [8B127886].mkv",
                  scope / "[ASW] Kusuriya no Hitorigoto - 33 [1080p HEVC][FF40CD63].mkv",
                  scope / "[EMBER] Kusuriya no Hitorigoto - 48.mkv"]
        final = [other / "S02E01-Maomao and Maomao [F878C427].mkv",
                 other / "S02E24-The Beginning [42003257].mkv"]

        def check():
            return inspect_season(scope, staged, [], [other], [], 0, video_reader=lambda _: final, explain=True)

        row = check()
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["coverage"]["total"], 24)
        self.assertEqual(row["coverage"]["folders"][str(scope)], [1, 9, 24])
        self.assertEqual(row["coverage"]["repeated"], [1, 24])
        staged[0] = scope / staged[0].name.replace("25v2", "26v2")
        self.assertEqual(check()["review"]["unmatched"], [str(staged[0])])
        staged[0] = scope / "[EMBER] Kusuriya no Hitorigoto - 49.mkv"
        self.assertNotIn("coverage", check())

    def test_kaiju_absolute_peer_and_special_only_scope(self):
        scope = Path("Kaiju No 8 S02 [0-0of_w0]")
        peer = Path("Kaijuu 8-gou S02 2025 [13-23EwE]")
        special = scope / "Kaiju.No..8.S02E00.Special.Episode.Hoshinas.Day.Off.1080p.mkv"
        files = [peer / f"[EMBER] Kaijuu 8-gou - {n}.mkv" for n in range(13, 24)]
        row = inspect_season(scope, [special], [], [peer], [], 0, video_reader=lambda _: files, explain=True)
        self.assertEqual(row["state"], "overlap")
        self.assertEqual(row["review"]["observed"][str(peer)], list(range(1, 12)))
        self.assertEqual(row["review"]["unassigned"], [str(special)])
        self.assertNotIn("coverage", row)

    def test_edgerunners_judas_abbreviation_only_in_season_two(self):
        scope = Path("Cyberpunk: Edgerunners S02 2026 [1of_w0]")
        peer = Path("Cyberpunk: Edgerunners S02 2026 [10EwE]")
        first = scope / "Cyberpunk.Edgerunners.S02E01.1080p.mkv"
        files = [peer / f"[Judas] Cyberpunk - S02E{n:02}.mkv" for n in range(1, 11)]
        files[5] = peer / "[Judas] Cyberpunk - S02E06..mkv"
        row = inspect_season(scope, [first], [], [peer], [], 0, video_reader=lambda _: files, explain=True)
        self.assertEqual(row["coverage"]["unseen"], [])
        self.assertEqual(row["coverage"]["repeated"], [1])
        files[5] = peer / "[Judas] Cyberpunk - S01E06.mkv"
        self.assertNotIn("coverage", inspect_season(scope, [first], [], [peer], [], 0,
                                                    video_reader=lambda _: files, explain=True))

    def test_overlap_keeps_unassigned_files_out_of_regular_numbers(self):
        for title, season, extra, ep in (
            ("Love Live! Superstar!!", 2, "11", 11),
            ("Senyoku no Sigrdrifa", 1, "08.5", 8),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} [1of_w0]")
                peer = Path(f"{title} S{season:02} [12Ew0]")
                files = [peer / f"{title}.S{season:02}E{n:02}.mkv" for n in range(1, 13) if n != ep]
                unknown = scope / f"[SubsPlease] {title} - {extra} (540p) [97A63324].mkv"
                first = scope / f"{title}.S{season:02}E01.mkv"
                result = inspect_season(scope, [unknown, first], [], [peer], [], 0, video_reader=lambda _: files)
                self.assertEqual(result["state"], "overlap")
                self.assertEqual(result["coverage"]["unassigned"], [str(unknown)])
                self.assertEqual(result["coverage"]["unseen"], [ep])
                self.assertEqual(result["coverage"]["repeated"], [1])

    def test_collision_suffix_preserves_explicit_season(self):
        scope = Path("Shiguang Dailiren, Link Click S03 2026 [12of24Ew0]")
        files = [scope / f"[ASW] Link Click S3 - {n:02} [1080p HEVC][6A77E348].mkv"
                 for n in range(1, 12)]
        last = scope / "[SubsPlease] Link Click S3 - 12 (480p) [410AE1A8].dup-5720fb4a8542.mkv"
        result = inspect_season(scope, files + [last], [], [], [], 0)
        self.assertEqual(result.get("owned"), list(range(1, 13)))
        self.assertIsNone(member_number(last.stem, 1, {"linkclick"}, []))
        self.assertIsNone(member_number(last.stem + ".partial", 3, {"linkclick"}, []))

    def test_repeated_fansub_episode_must_agree(self):
        scope = Path("Soar High! Isami, Tobe! Isami S01 1995 [6-6of50Ew0]")
        file = scope / "[Soldado-Subs] Tobe! Isami - 06 (S01E06) (AMZN 1080p H264 E-AC3) [691C72AE].mkv"
        result = inspect_season(scope, [file], [], [], [], 0)
        self.assertEqual(result.get("owned"), [6])
        self.assertEqual(result["known"], 50)
        self.assertEqual(result["missing"], [n for n in range(1, 51) if n != 6])
        self.assertEqual(inspect_season(Path("Soar High! Isami S01 [6-6of_w0]"),
                                        [file], [], [], [], 0)["known"], 50)
        for tag in ("S02E06", "S01E07"):
            self.assertIsNone(member_number(file.stem.replace("S01E06", tag), 1, {"tobeisami"}, []))
        self.assertIsNone(member_number(file.stem, 1, {"other"}, []))

    def test_multisub_release_tag_keeps_title_and_season_checks(self):
        title = "Marronnier Oukoku no Shichinin no Kishi"
        aliases = {"marronnieroukokunoshichininnokishi"}
        for episode in (4, 8, 10):
            stem = f"[Erai-raws] {title} - {episode:02} [540p AMZN WEB-DL AVC EAC3][MultiSub][906C0A0E]"
            self.assertEqual(member_number(stem, 1, aliases, []), episode)
            self.assertIsNone(member_number(stem, 2, aliases, []))
            self.assertIsNone(member_number(stem, 1, {"other"}, []))
            self.assertIsNone(member_number(stem.replace("MultiSub", "Special"), 1, aliases, []))

    def test_revision_cannot_fill_missing_season_episode(self):
        scope = Path("12-sai, Chicchana Mune no Tokimeki S02 [-6,8-12of12Ew0]")
        files = [scope / f"[DeadFish] 12-sai.: Chicchana Mune no Tokimeki 2nd Season - {n} [720p][AAC].mp4"
                 for n in ("01", "02", "03", "04", "05", "05v2", "06", "08", "09", "10", "11", "12")]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["missing"], [7])
        self.assertEqual(result["known"], 12)
        self.assertIsNone(member_number(files[0].stem, 1, {"12saichicchanamunenotokimeki"}, []))

    def test_cyborg_japanese_numbering_is_title_specific(self):
        scope = Path("Cyborg Kuro-chan S01 1999 [66of_w0]=engsubpending")
        files = [scope / f"サイボーグクロちゃん(1999) 第{n:02}話 「題名」 (WEB-record 640x480 x265).mp4"
                 for n in range(1, 67)]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["known"], 66)
        self.assertIsNone(member_number(files[0].stem, 1, {"other"}, []))
        self.assertIsNone(member_number(files[0].stem, 2, {"cyborgkurochan"}, []))

    def test_named_earlier_season_is_not_a_duplicate_of_later_release(self):
        for title, season, total, earlier, alias in (
            ("Yowamushi Pedal", 5, 25, "Yowamushi Pedal, Grande Road 2014 [24Ew0]", "Yowamushi Pedal"),
            ("Blue Orchestra", 2, 21, "Blue Orchestra, Ao no Orchestra [24Ew0]", "Ao no Orchestra"),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} [1of_w0]")
                other = Path(f"{alias} S{season:02} [{total}Ew0]")
                files = [other / f"[EMBER] {alias} S{season} - {n:02}.mkv" for n in range(1, total + 1)]
                first = scope / f"{title} S{season:02}E01.mkv"
                result = inspect_season(scope, [first], [], [other, Path(earlier)], [], 0,
                                        video_reader=lambda _: files)
                self.assertEqual(result["others"], [str(other)])
                self.assertEqual(result["coverage"]["repeated"], [1])
                unknown = Path(f"{title} [1of_w0]")
                self.assertIn(str(unknown), inspect_season(scope, [first], [], [unknown], [], 0)["others"])

    def test_local_release_coverage_across_season_folders(self):
        for title, season, total in (("Hypnosis Mic -Division Rap Battle- Rhyme Anima", 2, 13),
                                     ("Isekai wa Smartphone to Tomo ni", 2, 12),
                                     ("Kage no Jitsuryokusha ni Naritakute!", 2, 12),
                                     ("Kakkou no Iinazuke", 2, 12), ("Obey Me!", 2, 12),
                                     ("Spice and Wolf: Merchant Meets the Wise Wolf", 1, 25),
                                     ("Candy Caries", 1, 24),
                                     ("Celestial Bonds", 1, 18),
                                     ("To Be Winner", 1, 16),
                                     ("Mix - Meisei Story", 2, 24),
                                     ("Magilumiere Magical Girls Inc", 2, 12),
                                     ("Ichijyoma Mankitsu Gurashi", 1, 11),
                                     ("Shuiro no Kamen", 1, 12),
                                     ("Choujun! Choujou-senpai", 1, 12),
                                     ("FX Senshi Kurumi-chan", 1, 12),
                                     ("FX Fighter Kurumi-chan", 1, 12),
                                     ("GHOST CONCERT missing Songs", 1, 12),
                                     ("Yowamushi Pedal", 5, 25),
                                     ("KanColle", 2, 8), ("Major 2nd", 2, 25), ("Radiant", 2, 21),
                                     ("Sparks of Tomorrow", 1, 13), ("Tsurune", 2, 13), ("Vinland Saga", 2, 24)):
            with self.subTest(title=title):
                scope = Path("incoming") / f"{title} S{season:02} [1of_w0]"
                other = Path("library") / scope.name
                prefix = "[zza] Radiant - S02 - " if title == "Radiant" else f"[ASW] {title} S{season} - "
                files = [other / f"{prefix}{n:02} [1080p.x265].mkv" for n in range(1, total + 1)]
                release = "A Couple of Cuckoos" if title == "Kakkou no Iinazuke" else title
                staged = scope / f"[Trix] {release} S{season:02}E01.mkv"
                result = inspect_season(scope, [staged], [], [other], [], 0, video_reader=lambda _: files)
                self.assertEqual(result["coverage"]["total"], total)
                self.assertEqual(result["coverage"]["unseen"], [])
                self.assertEqual(result["coverage"]["repeated"], [1])

    def test_jujutsu_kaisen_second_season_absolute_numbers(self):
        scope = Path("Jujutsu Kaisen S02 2023 [17-17of23Ew0]=editionReview=check")
        other = Path("Jujutsu Kaisen S02 2023 [23Ew0]")
        files = [other / f"[ASW] Jujutsu Kaisen - {n} [1080p HEVC][0CB1B517].mkv" for n in range(25, 48)]
        revised = scope / "[SubsPlease] Jujutsu Kaisen - 41v2 (480p) [DD25421B].mkv"
        result = inspect_season(scope, [revised], [], [other], [], 0, video_reader=lambda _: files)
        self.assertEqual(result["coverage"]["repeated"], [17])
        self.assertEqual(result["coverage"]["unseen"], [])
        for ep in (24, 48):
            wrong = scope / f"Jujutsu Kaisen - {ep}.mkv"
            self.assertEqual(inspect_season(scope, [wrong], [], [], [], 0)["state"], "numbering-review")

    def test_kakegurui_revised_split(self):
        scope = Path("Kakegurui S01 2017 [12-12of12Ew0]")
        other = Path("Kakegurui, Kakegurui Compulsive Gambler S01 [5-11of_w0]")
        files = [other / f"[DeadFish] Kakegurui - {n:02}v2 [720p][AAC].mp4" for n in range(1, 10)]
        files.extend(other / f"[CCM] Kakegurui - Episode {n} - English Subbed (revised).mkv" for n in (10, 11))
        last = scope / "[CCM] Kakegurui - Episode 12 - English Subbed (Revised).mkv"
        result = inspect_season(scope, [last], [], [other], [], 0, video_reader=lambda _: files)
        self.assertEqual(result["coverage"]["total"], 12)
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [])
        self.assertIsNone(member_number(last.stem, 2, {"kakegurui"}, []))
        self.assertIsNone(member_number(last.stem, 1, {"other"}, []))

    def test_second_seasons_with_absolute_and_local_releases(self):
        for name, alias, total, original in (
            ("Sono Bisque Doll wa Koi wo Suru", "My Dress-Up Darling", 12, None),
            ("Seihantai na Kimi to Boku", "Seihantai", 13,
             "Seihantai na Kimi to Boku, You and I Are Polar Opposites"),
            ("Tsue to Tsurugi no Wistoria", "Wistoria", 12,
             "Tsue to Tsurugi no Wistoria, Wind and Sword"),
        ):
            with self.subTest(name=name):
                scope = Path(f"{name} S02 [2-2of_w0]")
                other = Path(f"{alias} S02 [{total}Ew0]")
                peers = [other]
                if original:
                    peers.append(Path(f"{original} [12Ew0]"))
                files = [other / f"[ASW] {name} - {n:02}.mkv" for n in range(13, 13 + total)]
                staged = [scope / f"[Judas] {alias} - S02E02v2.mkv"]
                if alias == "Wistoria":
                    staged.append(scope / "[Judas] Wistoria - S02E00.mkv")
                    staged.append(scope / "[SubsPlease] Tsue to Tsurugi no Wistoria - 12v2 (480p) [71DAC1FE].mkv")
                row = inspect_season(scope, staged, [], peers, [], 0, video_reader=lambda _: files)
                self.assertEqual(row["others"], [str(other)])
                self.assertEqual(row["coverage"]["repeated"], [2])
                self.assertEqual(row["coverage"]["unseen"], [])
                self.assertEqual(row["coverage"].get("unassigned", []), list(map(str, staged[1:])))

    def test_tanya_movie_does_not_supply_s02_episodes(self):
        scope = Path("Saga of Tanya the Evil S02 [9-9of_w0]")
        movie = Path("Youjo Senki, Saga of Tanya the Evil Movie 2019 [w0]=dup0.67GB")
        peer = Path("Youjo Senki, Saga Of Tanya The Evil S02 2026 [12of_w0]")
        row = inspect_season(scope, [scope / "Saga.of.Tanya.the.Evil.S02E09.mkv"],
                             [], [movie, peer], [], 0, video_reader=lambda p: [p / "Youjo Senki S2 - 09.mkv"])
        self.assertEqual(row["others"], [str(peer)])

    def test_split_and_overlapping_release_numbers(self):
        for title, season, total, staged, existing, repeated in (
            ("Blue Lock", 2, 14, "[EMBER] Blue Lock S2 - {:02}", "[SubsPlease] Blue Lock - {:02}", [13, 14]),
            ("365 Days To The Wedding", 1, 12, "365.Days.To.The.Wedding.S01E{:02}",
             "[EMBER] Kekkon suru tte, Hontou desu ka - {:02} V2", [5, 6]),
            ("7th Time Loop", 1, 12, "[HR] 7th.Time.Loop.S01E{:02}", "[ASW] 7th Time Loop - {:02}", [1, 2]),
            ("Elegy for the Henchmen Fist of the North Star", 1, 24,
             "Elegy.for.the.Henchmen.Fist.of.the.North.Star.S01E{:02}",
             "Elegy.for.the.Henchmen.Fist.of.the.North.Star.S01E{:02}", []),
        ):
            with self.subTest(title=title):
                scope = Path("incoming") / f"{title} S{season:02} [2of_w0]"
                other = Path("library") / scope.name
                numbers = range(25, 39) if season == 2 else range(1, 13)
                files = [scope / (staged.format(n) + ".mkv") for n in (repeated or range(13, 25))]
                members = [other / (existing.format(n) + ".mkv") for n in numbers]
                result = inspect_season(scope, files, [], [other], [], 0, video_reader=lambda _: members)
                self.assertEqual(result["state"], "overlap")
                self.assertEqual(result["coverage"]["total"], total)
                self.assertEqual(result["coverage"]["unseen"], [])
                self.assertEqual(result["coverage"]["repeated"], repeated)
        ambiguous = Path("Blue Lock S02 [1of_w0]")
        for ep in (1, 24, 39):
            self.assertEqual(inspect_season(ambiguous, [Path(f"Blue Lock - {ep}.mkv")],
                                            [], [], [], 0)["state"], "numbering-review")

    def test_elusive_samurai_absolute_batch_and_recap(self):
        first = Path("Nige Jouzu no Wakagimi, The Elusive Samurai S01 2024 [12EwE]")
        second = Path("The Elusive Samurai S02 [12Ew0]")
        regular = [first / f"[Trix] Nige Jouzu no Wakagimi - {n:02} v2 (WEB 1080p AV1 E-AC3) [Multi Subs] [11A55143].mkv"
                   for n in range(1, 13)]
        recap = first / "[Trix] Nige Jouzu no Wakagimi - 09.5 (480p) [07D2E36A].mkv"
        self.assertEqual(episodes(first.name, regular + [recap])[0], "completed")
        missing = regular[:8] + regular[9:] + [recap, first / "[Judas] Nigewaka - S01E9.5.mkv"]
        self.assertEqual(inspect_season(first, missing, [], [], [], 0)["missing"], [9])
        batch = [second / f"[Judas] Nigewaka - S02E{n}.mkv" for n in range(13, 25)]
        self.assertEqual(episodes(second.name, batch)[0], "completed")
        self.assertEqual(inspect_season(second, batch[:-1], [], [], [], 0)["missing"], [12])
        for bad in ("Nigewaka - S02E25", "Nigewaka - S01E13", "Other - S02E13"):
            self.assertEqual(episodes(second.name, batch + [Path(bad + ".mkv")])[0], "review")

    def test_gundam_shelf_prefix_is_not_a_shared_series_alias(self):
        scope = Path("Gundam, Mobile Suit Gundam GQuuuuuuX S01 [12of_w0]=missing1,2")
        files = [Path(f"Mobile.Suit.Gundam.GQuuuuuuX.S01E{ep:02}.720p.mkv") for ep in range(1, 13)]
        others = [Path("Gundam, Build Divers Re-RISE [4-4,14-26of_w0]"),
                  Path("Gundam, Mobile Suit Gundam GQuuuuuuX Beginning Movie 2025 [w0]")]
        rows = [{"active": "yes", "mapping_type": "alias_append", "alias": "GQuuuuuuX",
                 "canonical_title": "Gundam, Mobile Suit Gundam GQuuuuuuX"}]
        result = inspect_season(scope, files, [], others, rows, 0)
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["known"], 12)
        other = Path("GQuuuuuuX S01 [12Ew0]")
        result = inspect_season(scope, files, [], others + [other], rows, 0)
        self.assertEqual(result["others"], [str(other)])

    def test_firefly_wedding_counts_mixed_alias_finale_once(self):
        scope = Path("Hotaru no Yomeiri, Firefly Wedding S01 2026 [12of_w0]")
        files = [Path(f"[Trix] Firefly Wedding S01E{ep:02} [WEBRip 1080p AV1].mkv")
                 for ep in range(1, 13)]
        files.append(Path("[SubsPlease] Hotaru no Yomeiri - 12 (480p) [60961556].mkv"))
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["owned"], list(range(1, 13)))

    def test_cartoon_coverage_in_western_staging(self):
        for name, season, last, other, missing in (
            ("Futurama", 14, 9, 10, []),
            ("Grimsburg", 3, 11, 1, [12, 13]),
        ):
            title = f"{name} S{season:02}"
            scope = Path(f"/anime/{title} 2026 [10of_w0]")
            alias = Path(f"/western/{title} [{other}-{other}of_w0]")
            prefix = f"{name}.S{season:02}E"
            files = [scope / f"{prefix}{i:02}.720p.mkv" for i in range(1, last + 1)]
            other_files = [alias / f"{prefix}{other:02}.1080p.mkv"]
            result = inspect_season(scope, files, [], [alias], [], 0,
                                    video_reader={alias: other_files}.get)
            self.assertEqual(result["state"], "overlap")
            self.assertEqual(result["coverage"]["unseen"], missing)
            self.assertEqual(result["coverage"]["folders"][str(alias)], [other])

    def test_commas_inside_titles_do_not_link_unrelated_series_or_movies(self):
        scope = Path("/new/Pardon the Intrusion Im Home, Tadaima, Ojamasaremasu! S01 [7-7of_w0]")
        keeper = Path("/final/Tadaima, Ojama Saremasu! Pardon the Intrusion, I`m Home! S01 [12Ew0]")
        other = Path("/final/Tadaima, Okaeri [12Ew0]")
        files = [scope / "Pardon.the.Intrusion.Im.Home.S01E07.Busy.on.Christmas.mkv"]
        library = {keeper: [keeper / f"[ASW] Tadaima, Ojamasaremasu! - {i:02} [1080p HEVC].mkv"
                            for i in range(1, 13)]}
        result = inspect_season(scope, files, [], [keeper, other], [], 0, video_reader=library.get)
        self.assertEqual(result["others"], [str(keeper)])
        self.assertEqual(result["coverage"]["repeated"], [7])
        self.assertEqual(result["coverage"]["unseen"], [])
        summer = Path("/new/summer S01 [2of_w0]")
        movie = Path("/movies/Spring, Summer, Fall, Winter And Spring 2003 KOREAN [w0]")
        batch = {"name": "[Erai-raws] A3 - Season Spring and Summer - 01 ~ 12 [1080p]"}
        local = [summer / "_summer.S01E01.mkv", summer / "_summer.S01E02.mkv"]
        result = inspect_season(summer, local, [batch], [movie], [], 0)
        self.assertEqual(result["owned"], [1, 2])
        self.assertEqual((result["state"], result["known"]), ("covered", 2))
        generic = summer / "Summer.S01E01.mkv"
        for files in ([generic], [generic, local[1]]):
            self.assertIsNone(inspect_season(summer, files, [], [], [], 0)["known"])
        self.assertEqual(inspect_season(summer, local[:1], [], [], [], 0)["missing"], [2])
        ambiguous = {"name": "[Group] _summer - 01 ~ 02"}
        self.assertEqual(inspect_season(summer, local, [ambiguous], [], [], 0)["state"], "queue-review")

    def test_lockdown_combined_order_requires_episode_anchors(self):
        scope = Path("/new/Lockdown Zone Level X S01 [7-12of_w0]")
        files = [scope / f"Lockdown.Zone.Level.X.S01E{i:02}.{name}.1080p.mkv"
                 for i, name in enumerate(("Inheritance", "Signpost", "Witch", "Foreknowledge",
                                           "Blank.paper", "Future"), 7)]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["known"], 12)
        self.assertEqual(result["missing"], list(range(1, 7)))
        for title in ("Kankin Kuiki Level X", "監禁区域レベルX"):
            other = Path(f"/final/{title} S01 [6Ew0]")
            self.assertEqual(inspect_season(scope, files, [], [other], [], 0,
                                            video_reader=lambda _: [])["state"], "overlap")
        self.assertIsNone(inspect_season(scope, files[:-1], [], [], [], 0)["known"])

    def test_prodigy_explicit_two_part_premiere_only_in_overlap_report(self):
        new = Path("/new/Star Trek Prodigy S01 2021 [20-20of20Ew0]=check")
        old = Path("/final/Star Trek Prodigy S01 [20Ew0]")
        other = Path("/staging/Star Trek Prodigy S01 [2of_w0]")
        library = {old: [old / f"Star.Trek.Prodigy.S01E{i:02}.mkv" for i in [1, *range(3, 21)]],
                   other: [other / "Star.Trek.Prodigy.S01E01-E02.Lost-Found.720p.mkv"]}

        def inspect():
            return inspect_season(new, [new / "Star.Trek.Prodigy.S01E20.Supernova.Part.2.mkv"],
                                  [], list(library), [], 0, video_reader=library.get)

        result = inspect()
        self.assertEqual(result["state"], "overlap")
        self.assertEqual(result["coverage"]["unseen"], [])
        self.assertEqual(result["coverage"]["repeated"], [1, 20])
        self.assertNotIn("missing", result)
        library[other] = [other / "Star.Trek.Prodigy.S01E01.mkv"]
        self.assertEqual(inspect()["coverage"]["unseen"], [2])
        for bad in ("Star.Trek.Prodigy.S01E01-E03", "Other.S01E01-E02",
                    "Star.Trek.Prodigy.S02E01-E02", "Star.Trek.Prodigy.S01E01-E02-E03"):
            library[other] = [other / (bad + ".mkv")]
            self.assertNotIn("coverage", inspect())

    def test_overlap_evidence_is_not_a_download_or_merge_decision(self):
        old = Path("/final/B King S01 [12Ew0]")
        new = Path("/new/B King S01 [13-18of_w0]")
        files = [new / f"B.King.S01E{i:02}.mkv" for i in range(13, 19)]
        previous = [old / f"B.King.S01E{i:02}.mkv" for i in range(1, 13)]

        def inspect():
            return inspect_season(new, files, [], [old], [], 0, video_reader={old: previous}.get)

        files.append(new / "B.King.S01E13.720p.mkv")
        self.assertEqual(inspect()["coverage"]["repeated"], [13])
        previous.pop()
        result = inspect()
        self.assertEqual(result["state"], "overlap")
        self.assertNotIn("missing", result)
        self.assertEqual(result["coverage"]["unseen"], [12])
        self.assertEqual(result["coverage"]["folders"][str(new)], list(range(13, 19)))
        for bad in ("Other.S01E12.mkv", "B.King.S02E12.mkv", "B.King.S01E19.mkv",
                    "extras/B.King.S01E12.mkv"):
            previous.append(old / bad)
            self.assertNotIn("coverage", inspect())
            previous.pop()

    def test_split_seasons_need_the_union_not_another_download(self):
        for title, season, first, last, old in (
            ("B King", 1, 13, 18, "B King S01 [12Ew0]"),
            ("Cat Tales", 1, 15, 50, "Ugoku Neko Mukashi Banashi, Cat Tales [14Ew0]=short"),
            ("Blades of the Guardians", 2, 8, 8, "Blades of the Guardians S02 2026 [7Ew0]"),
        ):
            with self.subTest(title=title):
                scope = Path(f"{title} S{season:02} [{first}-{last}of_w0]")
                files = [Path(f"{title.replace(' ', '.')}.S{season:02}E{i:02}.1080p.mkv")
                         for i in range(1, last + 1)]
                if title == "Cat Tales":
                    files[:14] = [Path(p.name.replace("Cat.Tales", "Ugoku.Neko.Mukashi.Banashi"))
                                  for p in files[:14]]
                staged = files[first - 1:]
                self.assertEqual(inspect_season(scope, staged, [], [Path(old)], [], 0)["state"], "overlap")
                merged = inspect_season(scope, files + staged, [], [], [], 0)
                self.assertEqual(merged["state"], "covered")
                self.assertEqual(merged["known"], last)
                self.assertEqual(episodes(scope.name, files, lambda: [])[0], "completed")
                self.assertEqual(inspect_season(scope, files[:-1], [], [], [], 0)["missing"], [last])

    def test_post_season_alias_blocks_gap_recovery_in_both_directions(self):
        english = Path("Blue Orchestra S02 [21of_w0]")
        bilingual = Path("Ao no Orchestra S02, Blue Orchestra [21Ew0]")
        earlier = Path("Ao no Orchestra S01, Blue Orchestra [24Ew0]")
        for scope, other in ((english, bilingual), (bilingual, english)):
            files = [Path("Blue.Orchestra.S02E12.Choir.mkv")]
            folders = [scope, other, earlier]
            result = inspect_season(scope, files, [], folders, [], 0)
            self.assertEqual(result, {"state": "overlap", "others": [str(other)]})
            state, reason = episodes(scope.name, files, lambda: [], scope, lambda _: folders)
            self.assertEqual(state, "review")
            self.assertIn("Possible season overlap (1)", reason)

    def test_verified_first_season_gaps_without_season_tokens(self):
        for title in ("A3! Season Spring & Summer", "I-Chu - Halfway Through the Idol"):
            scope = Path(f"{title} [-8,10-12of_w0]")
            files = [Path(f"[SubsPlease] {title} - {n:02} (480p) [ABC12345].mkv")
                     for n in range(1, 13) if n != 9]
            self.assertEqual(inspect_season(scope, files, [], [], [], 0)["missing"], [9])
            self.assertIn("Unqueued: 9;", episodes(scope.name, files, lambda: [])[1])
            if title.startswith("A3!"):
                self.assertEqual(inspect_season(scope, files, [], [Path("A3 - Season Spring and Summer S01")],
                                                [], 0)["state"], "overlap")
            self.assertEqual(inspect_season(scope, files, [], [Path(title + " S01 [12Ew0]")],
                                            [], 0)["state"], "overlap")
        for title, other in (("Hortensia Saga", "Hortensia Saga 2021 S01"),
                             ("Heion Sedai no Idaten-tachi", "The Idaten Deities Know Only Peace S01")):
            scope = Path(title + " [-5,7-11of_w0]")
            files = [Path(title + " - 01.mkv")]
            self.assertEqual(inspect_season(scope, files, [], [Path(other + " [12Ew0]")],
                                            [], 0)["state"], "overlap")

    def test_missing_finales_respect_installment_aliases(self):
        for name, alias, season, last, gaps in (
            ("Mashin Creator Wataru", "Mashin Souzouden Wataru", 1, 23, [24]),
            ("IDOLiSH7", "IDOLiSH7 Second Beat!", 2, 13, [14, 15]),
        ):
            with self.subTest(name=name):
                scope = Path(f"{name} S{season:02} [{last}of_w0]")
                files = [Path(f"{name} S{season:02}E{i:02}.mkv") for i in range(1, last + 1)]
                self.assertEqual(inspect_season(scope, files, [], [], [], 0)["missing"], gaps)
                other = Path(f"/final/{alias} [{gaps[-1]}Ew0]")
                self.assertEqual(inspect_season(scope, files, [], [other], [], 0)["state"], "overlap")
                files.append(Path(f"[SubsPlease] {alias} - {last+1} (480p).mkv"))
                self.assertEqual(inspect_season(scope, files, [], [], [], 0)["missing"], gaps[1:])
        self.assertIsNone(member_number("IDOLiSH7 - 14", 2, {"idolish7"}, []))

    def test_short_seasons_count_unique_episodes_not_resolutions(self):
        for name, season, end in (("Krypto Saves the Day", 1, 4), ("One-Room TA", 1, 7),
                                  ("CoComelon Lane", 8, 3)):
            with self.subTest(name=name):
                scope = Path(f"{name} S{season:02} [{end}of_w0]")
                files = [Path(f"{name.replace(' ', '.')}.S{season:02}E{i:02}.{res}p.mkv")
                         for i in range(1, end + 1) for res in (720, 1080)]
                result = inspect_season(scope, files, [], [], [], 0)
                self.assertEqual(result["state"], "covered")
                self.assertEqual(result["known"], end)
                self.assertEqual(episodes(scope.name, files, lambda: [])[0], "completed")
                self.assertEqual(inspect_season(scope, files[:-2], [], [], [], 0)["missing"], [end])
                next_scope = Path(f"{name} S{season+1:02} [1of_w0]")
                first = Path(f"{name} S{season+1:02}E01.mkv")
                self.assertIsNone(inspect_season(next_scope, [first], [], [], [], 0)["known"])

    def test_coming_out_is_not_a_regular_episode(self):
        scope = Path("/new/I'm a Celebrity, Get Me Out of Here! S26 2026 [-2,22of22Ew0]=check")
        prefix = "Im.A.Celebrity.Get.Me.Out.Of.Here.S26E"
        files = [Path(prefix + f"{ep:02}.720p.mkv") for ep in (1, 2, 22)]
        files += [Path(prefix + f"23.Coming.Out.{size}p.mkv") for size in (720, 1080)]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["state"], "candidate")
        self.assertEqual(result["missing"], list(range(3, 22)))
        self.assertIn("Unqueued: 3,4", episodes(scope.name, files, lambda: [])[1])
        self.assertEqual(inspect_season(scope, files[-2:], [], [], [], 0)["state"], "numbering-review")
        for extra in (prefix + "23.mkv", prefix + "23.Coming.Outside.mkv", "Other.S26E23.Coming.Out.mkv"):
            self.assertIn(inspect_season(scope, files + [Path(extra)], [], [], [], 0)["state"],
                          ("numbering-review", "total-review"))

    def test_higurashi_gou_overlaps_2020_but_not_original_or_sotsu(self):
        title = "Higurashi no Naku Koro ni"
        gou = Path(f"/new/{title} Gou [24of_w0]")
        early = Path(f"/new/{title} (2020) [3of_w0]")
        files = {gou: [gou / f"[SubsPlease] {title} Gou - {n:02} (540p).mkv" for n in range(1, 25)],
                 early: [early / f"[SubsPlease] {title} (2020) - {n:02} (360p).mkv" for n in range(1, 4)]}
        files[early].append(early / f"[HorribleSubs] {title} (2020) - 01 [360p].mkv")
        others = [Path(f"/final/{title}, When They Cry [26Ew0]"), Path(f"/new/{title} Sotsu [15of_w0]")]
        for scope, peer in ((gou, early), (early, gou)):
            result = inspect_season(scope, files[scope], [], [peer, *others], [], 0, video_reader=files.get)
            self.assertEqual(result["state"], "overlap")
            self.assertEqual(result["others"], [str(peer)])
            self.assertEqual(result["coverage"]["repeated"], [1, 2, 3])
            self.assertEqual(result["coverage"]["unseen"], [])
            self.assertNotIn("missing", result)
        self.assertEqual(inspect_season(gou, files[gou], [], others, [], 0)["known"], 24)
        self.assertEqual(episodes(early.name, files[early], self.fail)[0], "review")

    def test_named_installments_match_followup_without_guessing_missing_season(self):
        for name, count in (("Gal to Kyouryuu", 12), ("PSYCHO-PASS 3", 8),
                            ("Higurashi no Naku Koro ni Sotsu", 15)):
            scope = Path(f"/new/{name} [{count}of_w0]")
            files = [Path(f"[SubsPlease] {name} - {n:02} (480p).mkv") for n in range(1, count + 1)]
            with self.subTest(name=name):
                result = inspect_season(scope, files, [], [], [], 0)
                self.assertEqual(result["state"], "covered")
                self.assertEqual(result["known"], count)
                self.assertEqual(inspect_season(scope, files[1:], [], [], [], 0)["state"], "numbering-review")
                other = Path(f"/final/{name} S02 [1Ew0]")
                self.assertEqual(inspect_season(scope, files, [], [other], [], 0)["state"], "overlap")
        files = [Path("Terror Man S01E01.mkv")]
        self.assertEqual(inspect_season(Path("Terror Man S01 [1of_w0]"), files, [], [], [], 0)["known"], 8)
        self.assertEqual(inspect_season(Path("Terror Man [1of_w0]"), files, [], [], [], 0)["state"],
                         "identity-review")

    def test_default_report_includes_only_known_unqueued_gaps_and_previous_reviews(self):
        rows = {
            "known": dict(state="candidate", known=13, missing=[13]),
            "marker": dict(state="candidate", known=None, total=13, missing=[13]),
            "queued": dict(state="pending", known=13, queued=[13]),
            "stalled": dict(state="pending", stalled=[13]),
            "complete": dict(state="covered"),
            "conflict": dict(state="total-review"),
        }
        self.assertEqual(set(report_rows(rows)), {"known", "stalled", "complete", "conflict"})
        self.assertEqual(set(report_rows(rows, "MARKER")), {"marker"})

    def test_kiff_individual_segments_require_split_order_not_paired_broadcast(self):
        scope = Path("/new/Kiff S02 [1,27,54of_w0]")
        files = [scope / f"Kiff.S02E{suffix}.720p.HEVC.x265-MeGusta.mkv" for suffix in
                 ("01.Kiff.Has.to.Sneeze", "27.Kiff.and.Barry.Save.Halfway.There.Day", "54.Kiff.Loses.Barry")]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["known"], 54)
        self.assertEqual(result["owned"], [1, 27, 54])
        self.assertIsNone(inspect_season(scope, files[:-1], [], [], [], 0)["known"])
        paired = scope / "Kiff.S02E01.Kiff.Has.to.Sneeze.Never.Meet.Your.Mailboxes.720p.mkv"
        self.assertEqual(inspect_season(scope, [paired, *files[1:]], [], [], [], 0)["state"],
                         "numbering-review")
        self.assertEqual(inspect_season(scope, files, [], [Path("/final/Kiff S02 [54Ew0]")], [], 0)["state"],
                         "overlap")

    def test_revival_tail_requires_matching_segment_order(self):
        scope = Path("/new/Mike Judge's Beavis and Butt-Head S04 2026 [-20,22of_w0]=check=raw")
        prefix = "Mike.Judges.Beavis.and.Butt-Head.S04E"
        files = [Path(prefix + f"{ep:02}.mkv") for ep in range(1, 20)]
        files.extend([Path(prefix + "20.Rescue.69-1-1.720p.mkv"),
                      Path(prefix + "22.Dumbasses.of.Wall.Street.720p.mkv")])
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["missing"], [21, 23, 24])
        self.assertEqual(result["known"], 24)
        self.assertIsNone(inspect_season(scope, files[:-1], [], [], [], 0)["known"])
        files.append(Path(prefix + "21.Put.Down.mkv"))
        self.assertEqual(inspect_season(scope, files, [], [], [], 0)["state"], "numbering-review")

    def test_season_tag_before_dash_is_local(self):
        aliases = {"hotelinhumans"}
        ranges = [(1, 12, 1, 0), (13, 25, 2, 12)]
        for tag in ("S2", "S02", "Season 2"):
            stem = f"[ASW] Hotel Inhumans {tag} - 12 [1080p HEVC][F86CC808]"
            self.assertEqual(member_number(stem, 2, aliases, ranges), 12)
            self.assertIsNone(member_number(stem, 1, aliases, ranges))
        for tag in ("S2 Omake", "Special S2", "S1", "S2 Part 2"):
            self.assertIsNone(member_number(f"Hotel Inhumans {tag} - 12", 2, aliases, ranges))
        self.assertEqual(member_number("Hotel Inhumans - 13", 2, aliases, ranges), 1)

    def test_stall_requires_every_copy_and_a_week_since_add(self):
        scope = Path("/new/Show, Series S01 [1of2Ew0]")
        slow = dict(name="Show.S01E02.mkv", state="stalledDL", added_on=1, last_activity=1, progress=.2)
        self.assertTrue(stalled(slow, 604801))
        for unknown in (None, -1, 0):
            self.assertFalse(stalled(dict(slow, added_on=unknown), 700000))
        for state in ("downloading", "uploading", "pausedDL", "metaDL"):
            other = dict(name="Series.S01E02.mkv", state=state)
            for queue in ([slow, other], [other, slow]):
                result = inspect_season(scope, [Path("Show.S01E01.mkv")], queue, [], [], 700000)
                self.assertEqual(result["stalled"], [])
                self.assertEqual(result["missing"], [])
        self.assertFalse(stalled(dict(slow, added_on=699999), 700000))

    def test_unmarked_folders_do_not_inherit_season_aliases(self):
        self.assertEqual(alias_index([dict(active="yes", mapping_type="alias_append", season="01")], None), {})

    def test_ownership_and_stalled(self):
        scope = Path("/new/Show, Series S01 [1of5Ew0]")
        files = [Path("Show.S01E01.mkv")]
        queue = [dict(name="Series.S01E02.mkv", state="downloading"),
                 dict(name="Show.S01E03.mkv", state="stalledDL", last_activity=1, added_on=1, progress=.2),
                 dict(name="Show.S02E04.mkv", state="stalledDL")]
        result = inspect_season(scope, files, queue, [], [], 700000)
        self.assertEqual(result["missing"], [4, 5])
        self.assertEqual(result["queued"], [2, 3])
        self.assertEqual(result["stalled"], [3])
        self.assertFalse(stalled(dict(state="stalledDL", last_activity=0), 700000))
        self.assertFalse(stalled(dict(state="stalledDL", last_activity=699999), 700000))

    def test_other_library_or_batch_prevents_gap(self):
        scope = Path("/new/Show, Series S01 [1of5Ew0]")
        files = [Path("Show.S01E01.mkv")]
        other = Path("/complete/Series S01 [5Ew0]")
        self.assertEqual(inspect_season(scope, files, [], [other], [], 0)["state"], "overlap")
        pack = dict(name="[Group] Series Season 1 Complete")
        self.assertEqual(inspect_season(scope, files, [pack], [], [], 0)["state"], "queue-review")

    def test_unknown_total_and_approved_alias(self):
        scope = Path("/new/Show S01 [1,3of_w0]")
        files = [Path("Show.S01E01.mkv"), Path("Show.S01E03.mkv")]
        result = inspect_season(scope, files, [], [], [], 0)
        self.assertEqual(result["missing"], [2])
        self.assertIsNone(result["total"])
        aliases = [dict(alias="Show", canonical_title="Long Name", active="yes", mapping_type="alias_append", season="1")]
        other = Path("/complete/Long Name S01 [3Ew0]")
        self.assertEqual(inspect_season(scope, files, [], [other], aliases, 0)["state"], "overlap")


if __name__ == "__main__":
    unittest.main()

"""Read-only gap candidates. Never infer absence or queue from a snapshot alone."""
from collections import Counter
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import re
import sys
import time

from media_mount_guard import PinnedPaths, preflight
from review_indexed_scope import (BLEACH_WAR, BUNNY_GIRL_S2, KIMIAI, NAMED_TOTALS, NIKKO_ARC, SANTA_CLAUS,
                                  alias_index, batch_identity,
                                  check_segment_order, expand_aliases, folder_index,
                                  member_number, member_numbers, mixed_story_order, norm, regular_files, season_identity,
                                  queue_coverage, release_episodes, season_overlaps, single_release, split_title,
                                  scheduled_holds, stalled, trailing_aliases)
import sort_finished_qbt_current as sorter


def indexed_files(path):
    return [Path(row["path"]) for row in sorter.indexed_videos(path)]


# Report-only boundaries, not season totals for routing or recovery.
OVERLAP_RELEASES = {
    # https://abema.tv/video/episode/54-106_s2_p12
    (2, "withvengeancesincerelyyourbrokensaintess"): (12, "published-set"),
    # https://tokyo-revengers-anime.com/news/archives/5069 (51-63)
    (4, "tokyorevengers"): (13, "broadcast"),
    # https://www.crunchyroll.com/watch/G50UMZQDP/wilks-daughter (absolute 62)
    (5, "goldenkamuy"): (13, "published-set"),
    # https://kusuriyanohitorigoto.jp/season2/episodes/25.php
    (1, "kusuriyanohitorigoto"): (24, "broadcast"),
    # https://kusuriyanohitorigoto.jp/season3/bd/vol2.php
    (3, "kusuriyanohitorigoto"): (12, "first-cour"),
    # https://aeoncinema-video.unext.jp/title/SID0305860?aeon=1
    (1, "kamuihesbehindyou"): (12, "broadcast"),
    # https://aoashi-pr.com/news/642/
    (2, "aoashi"): (12, "first-cour"),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26647
    (2, "captaintsubasa"): (39, "junior-youth"),
    # https://hokuto-anime.com/story/14.html
    (1, "hokutonoken2026"): (14, "first-cour"),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28823
    (4, "tenseishitaraslimedattaken"): (24, "published-set"),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28772
    (1, "marikowa"): (8, "broadcast"),
}


# Only accept these complete runs of unseasoned releases as prior-season evidence.
PRIOR_BATCHES = {
    # https://www.infos.inc/news/46239/ (first season finale)
    (2, "Kizu darake Seijo yori Houfuku wo Komete, With Vengeance Sincerely Your Broken Saintess"):
        ("kizudarakeseijoyorihoufukuwokomete", "[EMBER] Kizu darake Seijo yori Houfuku wo Komete - ", range(1, 13)),
    # https://tokyo-revengers-anime.com/news/archives/2424 (S01 ends at 24)
    (4, "Tokyo Revengers"): ("tokyorevengers", "[SubsPlease] Tokyo Revengers - ", range(20, 25)),
    (2, "Ao Ashi"): ("aoashi", "[ASW] Ao Ashi - ", range(1, 25)),
}


def golden_kamuy_archive(members):
    # Require the full absolute sequence, never infer it from a legacy count.
    absolute = []
    for file in members:
        early = re.fullmatch(r"\[Judas\] Golden Kamuy S([12]) - (\d{2})", file.stem)
        if early and 1 <= int(early[2]) - 12 * (int(early[1]) - 1) <= 12:
            absolute.append(int(early[2]))
            continue
        later = re.fullmatch(r"\[(?:SubsPlease|ASW)\] Golden Kamuy - (\d{2})(?:v\d+)? "
                            r"(?:\(480p\) |\[1080p HEVC\])\[[0-9A-F]{8}\]", file.stem)
        if not later or int(later[1]) < 25:
            return False
        absolute.append(int(later[1]))
    return sorted(absolute) == list(range(1, 63))


def apothecary_third_cour(path, members):
    # The legacy S01 marker is the highest absolute number, not the file count.
    if split_title(path) != ("Kusuriya no Hitorigoto", 1) or len(members) != 12:
        return False
    return all(f.parent == path and re.fullmatch(
        r"\[SubsPlease\] Kusuriya no Hitorigoto - (?:49|5\d|60)(?:v\d+)? \(480p\) \[[0-9A-F]{8}\]\.mkv", f.name)
        for f in members) and sorted(sorter.parse_episode(f.name, 3) or 0 for f in members) == list(range(1, 13))


def overlap_coverage(scope, files, others, video_reader, season, aliases, ranges, total, *, explain=False,
                     release=None):
    if release and total is None:
        total = release[0]
    # Describe indexed numbers only. Neither edition equivalence nor playback is implied.
    if season == 2 and "withvengeancesincerelyyourbrokensaintess" in aliases:
        aliases = aliases | {"kizudarakeseijoyorihoufukuwokomete"}
    # Full Gate is also distributed as S03. Its announced run includes
    # unaired episodes: https://www.youtube.com/watch?v=qRdCSqwkg5M
    full_gate = ((season == 1 and "umayurufullgate" in aliases) or
                 (season == 3 and "umayuru" in aliases))
    if full_gate and total is None:
        total = 26
    # https://www.tv-tokyo.co.jp/broad_tvtokyo/program/detail/202610/27169_202610262400.html
    war = season in (1, 17) and BLEACH_WAR.intersection(aliases)
    if war and total is None:
        total = 50
    # https://animenewswire.com/anime-series/the-dukes-son-claims-he-wont-love-me-yet-showers-me-with-adoration/
    if season == 1 and aliases.intersection(KIMIAI):
        aliases = aliases | KIMIAI
        if total is None:
            total = 12
    # Blu-ray episode list: https://www.youtube.com/watch?v=rOk5bMOLQY8
    hitori = season == 2 and aliases.intersection({"hitorinoshita", "hitorinoshitatheoutcast"})
    if hitori and total is None:
        total = 24
    # https://www.cyberpunk.net/en/edgerunners2
    edgerunners = season == 2 and "cyberpunkedgerunners" in aliases
    if edgerunners and total is None:
        total = 10
    # https://kaiju-no8.net/onair/ lists Hoshina separately from S02.
    kaiju = season == 2 and aliases.intersection({"kaijuno8", "kaijuu8gou"})
    if kaiju and total is None:
        total = 11
    # https://kusuriyanohitorigoto.jp/season2/episodes/25.php through 48.php
    apothecary = season == 2 and "kusuriyanohitorigoto" in aliases
    if apothecary and total is None:
        total = 24
    # https://www.crunchyroll.com/watch/GN7UND5E1/no-dreams-of-santa-claus
    santa = season == 2 and bool(BUNNY_GIRL_S2 & aliases)
    if santa and total is None:
        total = 13
    counts = Counter()
    folders = {}
    prior_seasons = {}
    other_seasons = {}
    unassigned = []
    unreadable = []
    unmatched = []
    for path in [scope, *map(Path, others)]:
        members = files if path == scope else video_reader(path)
        wrapper_match = single_release(path)
        if wrapper_match and (len(members) != 1 or members[0].stem != path.name
                              or int(wrapper_match[2]) != season or norm(wrapper_match[1]) not in aliases):
            if not explain:
                return None
            unreadable.append(str(path))
            continue
        # Only describe a direct peer's legacy first-season wrapper. Never
        # infer episodes from its marker or authorize moves from this report.
        nested = {file.parent for file in members if file.parent != path}
        if nested and len(nested) == 1 and path != scope and season == 1 and total:
            wrapper = next(iter(nested))
            label = re.fullmatch(r"(.+) \[\d+of_w0\]", wrapper.name)
            if wrapper.parent == path and label and norm(label[1]) in aliases:
                nested.clear()
        if not members or nested:
            if not explain:
                return None
            unreadable.append(str(path))
            continue
        if (path != scope and season in (1, 3) and "kusuriyanohitorigoto" in aliases
                and apothecary_third_cour(path, members)):
            owned = list(range(1, 13))
            if season == 1:
                other_seasons[str(path)] = dict(season=3, owned=owned)
            else:
                folders[str(path)] = owned
                counts.update(owned)
            continue
        # The legacy 2001 label alone cannot establish Junior Youth.
        if release == (39, "junior-youth") and not all(
                f.stem.startswith(("[ASW] Captain Tsubasa S2 - ", "[SubsPlease] Captain Tsubasa S2 - "))
                for f in members):
            unreadable.append(str(path))
            continue
        if path != scope and season == 5 and "goldenkamuy" in aliases and split_title(path)[0] == "Golden Kamuy 2018":
            if golden_kamuy_archive(members):
                # https://www.crunchyroll.com/watch/GWDU78138/town-of-reunions (absolute 50)
                folders[str(path)] = list(range(1, 14))
                counts.update(folders[str(path)])
            else:
                unreadable.append(str(path))
            continue
        peer_title, peer_season = split_title(path)
        prior = PRIOR_BATCHES.get((season, peer_title))
        if path != scope and peer_season is None and prior and prior[0] in aliases:
            key, prefix, expected = prior
            owned = sorted(member_number(f.stem, 1, {key}, []) or 0 for f in members)
            if owned == list(expected) and all(f.stem.startswith(prefix) for f in members):
                prior_seasons[str(path)] = dict(season=1, owned=owned)
            else:
                unreadable.append(str(path))
            continue
        numbers = []
        # Require both endpoints before accepting a peer's title-less filenames.
        apothecary_disc = apothecary and path != scope and {
            "S02E01-Maomao and Maomao [F878C427]", "S02E24-The Beginning [42003257]"
        } <= {f.stem for f in members}
        # Older library encodes omit the series name. Only describe their
        # numbering in overlap reports, never in queue or move decisions.
        legacy = season == 1 and path != scope and aliases.intersection(
            {"hortensiasaga", "heionsedainoidatentachi"})
        for file in members:
            # A mixed peer also holds a different series (https://www.adultswim.com/videos/ninja-kamui).
            if (season == 1 and "kamuihesbehindyou" in aliases and path != scope
                    and re.fullmatch(r"\[Sokudo\] Ninja Kamui - S01E(?:0[1-9]|1[0-3])(?: v2)? "
                                     r"\[1080p AV1\]\[dual audio\]", file.stem)):
                unassigned.append(str(file))
                continue
            if (season == 2 and "yaseinolastbossgaarawareta" in aliases and path != scope
                    and split_title(path)[1] == 2 and file.name == "[Judas] Yasei no - S02E12.mkv"):
                numbers.append(12)
                continue
            # The arc title alone establishes the season for unnumbered releases.
            if santa and (n := member_number(file.stem, 1, SANTA_CLAUS, [])):
                numbers.append(n)
                continue
            if apothecary:
                absolute = re.fullmatch(
                    r"(?:S02E(\d{2}) - )?\[(?:ASW|EMBER|SubsPlease)\] Kusuriya no Hitorigoto - "
                    r"(\d{2})(?:v\d+)?(?: (?:\(480p\) |\[1080p HEVC\])\[[A-F0-9]{8}\])?", file.stem)
                if absolute:
                    n = int(absolute[2]) - 24
                    if 1 <= n <= 24 and (not absolute[1] or int(absolute[1]) == n):
                        numbers.append(n)
                    else:
                        unmatched.append(str(file))
                    continue
                if apothecary_disc and (bare := re.fullmatch(
                        r"S02E(\d{2})-(?!E\d|.*S\d+E\d)[A-Z][^\[\]]+ \[[0-9A-F]{8}\]", file.stem)):
                    numbers.append(int(bare[1]))
                    continue
            if edgerunners:
                short = re.fullmatch(r"\[Judas\] Cyberpunk - S02E(0[1-9]|10)\.?", file.stem)
                if short:
                    numbers.append(int(short[1]))
                    continue
            if kaiju:
                absolute = re.fullmatch(r"\[EMBER\] Kaijuu 8-gou - (1[3-9]|2[0-3])", file.stem)
                if absolute and re.search(r"\bS02\b", path.name):
                    numbers.append(int(absolute[1]) - 12)
                    continue
                if file.stem.startswith("Kaiju.No..8.S02E00.Special.Episode.Hoshinas.Day.Off."):
                    unassigned.append(str(file))
                    continue
            if war:
                n = (member_number(file.stem, 1, BLEACH_WAR, []) or
                     member_number(file.stem, 17, BLEACH_WAR | {"bleach"}, []))
                if not n and re.fullmatch(
                        r"\[ASW\] Bleach Thousand-Year Blood War - 01 Sennen Kessen Hen "
                        r"\[1080p HEVC x265 10Bit\]\[AAC\]\[[0-9A-F]{8}\]", file.stem):
                    n = 1
                if not n or n > total:
                    unmatched.append(str(file))
                else:
                    numbers.append(n)
                continue
            if hitori:
                disc = re.fullmatch(r"Hitori no Shita - The Outcast S2 - (\d{2}) \(1280x720 HEVC2 AAC\)",
                                    file.stem)
                if (disc and disc[1] == "00") or re.fullmatch(
                        r"(?:\[AceAres\] Hitori No Shita - The Outcast S2 – "
                        r"(?:Hitori No Shita Raten Taishou Arc Pre-Broadcast Special|OVA 1)|"
                        r"\[GuodongSubs\] The Outcast S2 OVA \[1080p\]) \[[A-F0-9]{8}\]", file.stem):
                    unassigned.append(str(file))
                    continue
                sub = re.fullmatch(r"\[GuodongSubs\] Hitori no Shita - EP(19|2[0-4])"
                                   r"(?:v2| \(2\))? \[[A-F0-9]{8}\]", file.stem)
                if disc or (sub and re.search(r"\bS02\b", path.name)):
                    numbers.append(int((disc or sub)[1]))
                    continue
            if season == 2 and "mairimashitairumakun" in aliases:
                disc = re.fullmatch(
                    r"\[Shiniori-Raws\] Mairimashita! Iruma-kun S2 - (?:(\d{2})|21 END|NCOP|NCED) "
                    r"\(BD 1280x720 x264 10bit AAC\)", file.stem)
                if disc:
                    if disc[1]:
                        numbers.append(int(disc[1]))
                    elif "21 END" in file.stem:
                        numbers.append(21)
                    else:
                        unassigned.append(str(file))
                    continue
            if season == 2 and "tsuetotsuruginowistoria" in aliases and re.fullmatch(
                    r"\[Judas\] Wistoria - S02E00|"
                    r"\[SubsPlease\] Tsue to Tsurugi no Wistoria (?:S2 - 00|- (?:0[1-9]|1[0-2])v2) "
                    r"\(\d{3,4}p\) \[[A-F0-9]{8}\]", file.stem):
                unassigned.append(str(file))
                continue
            # A seasonless release in S02 or a fractional special cannot fill a TV gap.
            if ((season == 2 and "lovelivesuperstar" in aliases and re.fullmatch(
                    r"\[SubsPlease\] Love Live! Superstar!! - \d{2} \(\d{3,4}p\) \[[A-F0-9]{8}\]", file.stem))
                    or (season == 2 and "magiarecord" in aliases and re.fullmatch(
                    r"\[SubsPlease\] Magia Record S2 - 07\.5 \(\d{3,4}p\) \[[A-F0-9]{8}\]", file.stem))
                    or (season == 1 and "senyokunosigrdrifa" in aliases and re.fullmatch(
                    r"\[SubsPlease\] Senyoku no Sigrdrifa - 08\.5 \(\d{3,4}p\) \[[A-F0-9]{8}\]", file.stem))):
                unassigned.append(str(file))
                continue
            if legacy and (bare := re.fullmatch(
                    r"S01E(\d{2})-(?!E\d|.*S\d+E\d)[A-Z][^\[\]]+ \[[0-9A-F]{8}\]", file.stem)):
                numbers.append(int(bare[1]))
                continue
            if full_gate:
                # Never accept seasonless "Umayuru" as a Full Gate episode.
                n = (member_number(file.stem, 3, {"umayuru"}, []) or
                     member_number(file.stem, 1, {"umayurufullgate"}, []))
                if not n or n > total:
                    unmatched.append(str(file))
                else:
                    numbers.append(n)
                continue
            if season == 1 and "startrekprodigy" in aliases and re.fullmatch(
                r"(?i)Star[ ._-]+Trek[ ._-]+Prodigy[ ._-]+S01E01-E02\.Lost-Found"
                r"(?:\.\d{3,4}p(?:\.HEVC\.x265-MeGusta)?)?",
                file.stem,
            ):
                numbers.extend((1, 2))
            else:
                parsed = member_numbers(file.stem, season, aliases, ranges)
                if any(not n or (total is not None and n > total) for n in parsed):
                    if not explain:
                        return None
                    unmatched.append(str(file))
                    continue
                numbers.extend(parsed)
        if not numbers and not explain:
            return None
        folders[str(path)] = sorted(set(numbers))
        counts.update(numbers)
    # Never infer gaps from ambiguous members, missing index rows or a folder label.
    if total is None or unmatched or unreadable or not all(folders.values()):
        return dict(review=dict(known=total, observed=folders, unmatched=sorted(unmatched),
                                unreadable=sorted(unreadable), unassigned=sorted(unassigned)))
    if any(not n or n > total for n in counts):
        return None
    result = dict(total=total, folders=folders, unseen=sorted(set(range(1, total + 1)) - counts.keys()),
                  repeated=sorted(n for n, count in counts.items() if count > 1))
    if release and total == release[0]:
        result["extent"] = release[1]
    if prior_seasons:
        result["prior_seasons"] = prior_seasons
    if other_seasons:
        result["other_seasons"] = other_seasons
    if unassigned:
        result["unassigned"] = sorted(unassigned)
    return dict(coverage=result)


def act_ii_installments(files):
    # Legacy S02 mixes the original Act II and its sequel. Show every copy,
    # but never derive missing episodes or edition equivalence from this split.
    # https://www.crunchyroll.com/watch/GY8DE8J5Y/ace-of-diamond
    # https://diaace.com/arrivals/8318/
    parts = {"S03": [], "S04": []}
    for file in files:
        stem = file.stem
        if re.match(r"(?i)^(?:\[[^]]+\]\s*)?Ace of Diamond Act II - ", stem):
            n = member_number(stem, 1, {"aceofdiamondactii"}, [])
            if not n or n > 52:
                return {}
            parts["S03"].append(n)
            continue
        if re.match(r"(?i)^(?:\[[^]]+\]\s*)?Ace of Diamond Act II S2 - ", stem):
            n = member_number(stem, 2, {"aceofdiamondactii"}, [])
        else:
            n = member_number(stem, 4, {"dianoace", "aceofthediamond", "diamondnoace"}, [])
        if not n or n > 25:
            return {}
        parts["S04"].append(n)
    return {key: sorted(values) for key, values in parts.items() if values}


def inspect_season(scope, files, queue, folders, rows, now, *, video_reader=indexed_files, explain=False):
    if single_release(scope):
        return dict(state="identity-review")
    batch = batch_identity(scope)
    title, season = batch or split_title(scope)
    # A legacy S01 label can contain only absolute S02 releases. Redirect
    # overlap lookup, never gap recovery, and only for a homogeneous set.
    absolute_last_boss = season == 1 and norm(title) == "yaseinolastbossgaarawareta" and files and all(
        re.fullmatch(r"\[(?:ASW|SubsPlease)\] Yasei no Last Boss ga Arawareta! - (?:1[3-9]|2[0-4])"
                     r"(?:v\d+)? (?:\(480p\) |\[1080p HEVC\])\[[A-F0-9]{8}\]", file.stem)
        for file in files)
    if absolute_last_boss:
        season = 2
    named = season is None and norm(title) in NAMED_TOTALS
    if not files or (not season and not named):
        return dict(state="identity-review")
    aliases, ranges, totals = season_identity(title, season)
    files = regular_files(title, season, files)
    if not files:
        return dict(state="numbering-review")
    if not check_segment_order(title, season, files, totals):
        return dict(state="numbering-review")
    if not aliases or len(totals) > 1:
        return dict(state="identity-review")
    lookup = rows if isinstance(rows, dict) else alias_index(rows, season)
    expand_aliases(aliases, lookup)
    others = season_overlaps(scope, season, aliases | trailing_aliases(scope), folders)
    if mixed_story_order(aliases, season):
        # As in recovery, different distributors can assign one number to
        # different stories. Even a contiguous set cannot establish coverage.
        story = dict(files=len(files), reason="Mixed episode orders; verify by story title")
        if explain:
            story["members"] = sorted(file.name for file in files)
        return dict(state="overlap" if others else "numbering-review",
                    others=sorted(others), story_order=story)
    # https://www.mission-yozakura-family.com/bddvd/2ndbox02.html
    # Report only: a fully tagged S01 set is not evidence of an S02 overlap.
    # Never relax the recovery veto for missing episodes or mixed folders.
    if (season == 2 and norm(title) == "yozakurasanchinodaisakusenmissionyozakurafamily"
            and len(others) == 1 and totals <= {24}
            and all(f.parent == scope and re.search(r"(?i)\bS02E\d{2}\.", f.name) for f in files)
            and sorted(member_number(f.stem, season, aliases, ranges) or 0 for f in files) == list(range(1, 25))):
        peer = Path(next(iter(others)))
        if split_title(peer) == ("Mission Yozakura Family, Yozakura-san Chi no Daisakusen", None):
            first = video_reader(peer) or []
            if (all(f.parent == peer for f in first)
                    and sorted(f.stem.split("-", 1)[0] for f in first) == [f"S01E{n:02}" for n in range(1, 28)]):
                others.clear()
                totals = {24}
    if season == 3 and norm(title.split(",")[0]) == "kusuriyanohitorigoto":
        for peer in season_overlaps(scope, 1, aliases, folders):
            path = Path(peer)
            if split_title(path) == ("Kusuriya no Hitorigoto", 1) and apothecary_third_cour(path, video_reader(path)):
                others.add(peer)
    if ((season == 2 and norm(title) == "aceofdiamondactii") or
            (others and season == 4 and "aceofthediamondactiisecondseason" in aliases)):
        result = dict(state="overlap", others=sorted(others)) if others else dict(state="numbering-review")
        parts = act_ii_installments(files)
        if parts:
            result["installments"] = parts
        return result
    releases = release_episodes(others)
    if others and not releases:
        result = dict(state="overlap", others=sorted(others))
        # ITVX numbers Supernova Part 2 as S01E20. Only use this order for overlap evidence.
        if norm(title) == "startrekprodigy" and season == 1 and not totals:
            totals = {20}
        release = (OVERLAP_RELEASES.get((season, norm(title))) or
                   OVERLAP_RELEASES.get((season, norm(title.split(",")[0]))))
        # Arc-local S01 is series S02. Volumes 4-6 are announced, not necessarily available.
        # https://www.tougenanki-anime.com/bd/season2/bd_6/
        if season in (1, 2) and norm(title.split(",")[0]) in NIKKO_ARC:
            release = (24, "announced")
        # The short title alone is ambiguous. Match the 2026 broadcast only.
        # https://www.bnfw.co.jp/eye/articles/n26746/
        if season == 1 and norm(title) == "mao" and all(
                any(file.name.startswith(prefix) for file in files)
                for prefix in ("MAO.S01E01.Nanoka.and.Mao.", "MAO.S01E26.Yurakos.World.")):
            release = (26, "broadcast")
        if totals or explain or release:
            evidence = overlap_coverage(scope, files, result["others"], video_reader, season,
                                        aliases, ranges, next(iter(totals), None), explain=explain,
                                        release=release)
            if evidence:
                result.update(evidence)
        return result
    if batch or absolute_last_boss:
        return dict(state="identity-review")
    counts = Counter(n for file in files for n in member_numbers(file.stem, season, aliases, ranges))
    seen = counts.keys()
    if None in seen or 0 in seen:
        return dict(state="numbering-review")
    marker = re.search(r"\[(?:[-,\d]+of)?(\d+)Ew", scope.name)
    recorded = int(marker[1]) if marker else None
    known = next(iter(totals), None)
    total = known or recorded
    if (known and recorded and known != recorded) or not max(seen) <= (total or max(seen)) <= 5000:
        return dict(state="total-review")
    gaps = set(range(1, (total or max(seen)) + 1)) - seen
    repeated = sorted(n for n, count in counts.items() if count > 1)
    # Never assign a season to a gap or qB candidate from a title alone.
    if named:
        if gaps:
            return dict(state="numbering-review")
        return dict(state="covered", total=total, known=known, owned=sorted(seen),
                    queued=[], stalled=[], missing=[], repeated=repeated)
    coverage = queue_coverage(queue, season, aliases, ranges, gaps, now)
    if coverage["state"] == "queue-review":
        # Unseen locally is not missing: the unresolved batch may own these episodes.
        return dict(coverage, local=dict(known=known, total=total, owned=sorted(seen),
                                        unseen=sorted(gaps), repeated=repeated))
    queued, slow = coverage["queued"], coverage["stalled"]
    held = gaps & (releases | scheduled_holds(aliases, season, now))
    return dict(state="candidate" if gaps - queued - held else "covered" if total and not gaps else "pending",
                total=total, known=known, owned=sorted(seen), queued=sorted(queued),
                stalled=sorted(slow - held), missing=sorted(gaps - queued - held), repeated=repeated,
                **({"release_review": sorted(held)} if held else {}))


def report_rows(results, focus=""):
    if focus:
        return {p: r for p, r in results.items() if focus.casefold() in p.casefold()}
    # A folder marker alone is not evidence of a released, unowned episode.
    return {p: r for p, r in results.items()
            if r["state"] in ("covered", "total-review", "queue-review") or r.get("stalled") or r.get("coverage")
            or r.get("repeated") or r.get("installments") or r.get("release_review") or r.get("story_order")
            or (r["state"] == "candidate" and r.get("known") and r.get("missing"))}


def main():
    started = time.monotonic()
    roots = [sorter.ANIME_STAGING, sorter.EASTERN_STAGING, sorter.ws_root_for(None),
             sorter.WESTERN_FINAL.parent / "_w2sort"]
    required = [*roots, sorter.ANIME_FINAL, sorter.EASTERN_FINAL, sorter.WESTERN_FINAL, sorter.EASTERN_MOVIE_ROOT]
    preflight(required)
    with PinnedPaths(required) as pins:
        client = sorter.QbtClient()
        queue = client.info()
        rows = sorter.manual_alias_rows()
        with redirect_stdout(sys.stderr):
            count = sorter.load_library_index(queue)
        if not count:
            raise ValueError("no library snapshot")
        paths = [Path(row["path"]) for root in required for row in sorter.indexed_children(root)
                 if int(row.get("is_dir") or 0) == 1]
        index = folder_index(paths)
        for item in queue:
            item["_key"] = norm(item["name"])
        results, lookups = {}, {}
        focus = os.getenv("MEDIA_INVENTORY_MATCH", "")
        now = time.time()
        for path in paths:
            if path.parent not in roots:
                continue
            files = indexed_files(path)
            if any(file.parent != path for file in files):
                results[str(path)] = dict(state="nested-review")
            else:
                season = (batch_identity(path) or split_title(path))[1]
                if season not in lookups:
                    lookups[season] = alias_index(rows, season)
                results[str(path)] = inspect_season(path, files, queue, index, lookups[season], now,
                                                    explain=bool(focus and focus.casefold() in str(path).casefold()))
        pins.recheck()
    # Detailed exports are opt-in. Keep the default interactive report bounded.
    selected = report_rows(results, focus)
    print(json.dumps(dict(entries=count, qb=len(queue), aliases=len(rows),
                          elapsed=round(time.monotonic() - started, 3),
                          counts=Counter(r["state"] for r in results.values()), results=selected)))


if __name__ == "__main__":
    main()

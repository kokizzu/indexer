"""Check a single indexed title without decoding, mutating files or adding torrents."""
from collections import defaultdict
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time

import media_integrity_gate as gate
import sort_finished_qbt_current as sorter
from media_mount_guard import PinnedPaths
from sort_finished_qbt_current import GLOBAL_ANIME_EPISODE_NUMBERING, KNOWN_WESTERN_SEASON_TOTALS


def norm(text):
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def title_keys(title):
    # Keep punctuation inside known titles, including bilingual folder names.
    joined = title
    if "," in title:
        joined = re.sub(r"(?i)\bWake Up,\s*(?=Girls?\b)", "Wake Up ", joined)
        joined = re.sub(r"(?i)\bTantei wa Mou,\s*(?=Shindeiru\b)", "Tantei wa Mou ", joined)
        joined = re.sub(r"(?i)\bI,\s*(?=Jack Wright\b)", "I ", joined)
        joined = re.sub(r"(?i)\b(It['’]?s Florida),\s*(?=Man\b)", r"\1 ", joined)
        joined = re.sub(r"(?i)\bTadaima,\s*(?=Ojama\s*Saremasu\b|Okaeri\b)", "Tadaima ", joined)
        joined = re.sub(r"(?i)(Ojama\s*Saremasu!)\s+(?=Pardon the Intrusion\b)", r"\1, ", joined)
        joined = re.sub(r"(?i)\bPardon the Intrusion,\s*(?=I['\x60’]?m Home\b)", "Pardon the Intrusion ", joined)
        joined = re.sub(r"(?i)\bSpring, Summer, Fall, Winter And Spring\b",
                        "Spring Summer Fall Winter And Spring", joined)
    parts = joined.split(",")
    # Some batches repeat the exact release title instead of a translated alias.
    if len(parts) == 1 and (repeat := re.fullmatch(r"([^()]+?) \(\1\)", joined)):
        parts = [repeat[1]]
    # The leading shelf label groups different Gundam series, not aliases.
    if norm(parts[0]) == "gundam" and any(norm(part) for part in parts[1:]):
        parts = parts[1:]
    return {norm(s) for s in [title, *parts]} - {""}


HIGURASHI_GOU = {"higurashinonakukoroni2020", "higurashinonakukoronigou"}
LOCKDOWN_TITLES = {"lockdownzonelevelx", "kankinkuikilevelx", "監禁区域レベルx"}
NIGEWAKA_TITLES = {"nigejouzunowakagimi", "theelusivesamurai", "nigewaka"}
OTHER_WAY_TITLES = frozenset(map(norm, sorter.OTHER_WAY_TITLES))
ORIGINAL_FIANCE_TITLES = frozenset({"90dayfiance", "90dayfiancé"})

# Published episodes, not final counts. Never use these to promote a season.
# https://whenitsout.com/tv/90-day-fiance-the-other-way-season-8/
AIRED_THROUGH = {(title, 8): 13 for title in OTHER_WAY_TITLES}
# Only independently dated entries, not the undated season placeholders.
# https://thetvdb.com/series/the-1-club-au/seasons/official/4
AIRED_EPISODES = {("the1percentclubau", 4): {1, 3, 4}}

# https://anihk.com/en/news/twisted-wonderland-savanaclaw-eight-episode-calendar
SAVANACLAW_TITLE = "disneytwistedwonderlandtheanimation"
SAVANACLAW_DATES = ("2026-12-23", "2026-12-30", "2027-01-06", "2027-01-13",
                    "2027-01-20", "2027-01-27", "2027-02-03", "2027-02-10")


def scheduled_holds(aliases, season, now):
    if season == 2 and SAVANACLAW_TITLE in aliases:
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        return {ep for ep, day in enumerate(SAVANACLAW_DATES, 1) if today <= day}
    # Only the restart is confirmed. Re-evaluate on that date rather than
    # inventing a weekly release calendar for the remainder of either show.
    if season == 1:
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        # https://www.crunchyroll.com/news/latest/2026/12/21/from-far-away-anime-second-cour-premiere-date
        if aliases & {"kanatakara", "fromfaraway"} and today < "2027-01-03":
            return set(range(13, 25))
        # https://www.oricon-group.com/news/9610/
        if "spiritcircle" in aliases and today < "2027-01-08":
            return set(range(8, 19))
    # https://rewindclan.com/show/wentworth-halfway-home-2026
    # Only allow recovery after the Australian release day, never infer ownership.
    if season == 1 and aliases & sorter.BEYOND_BARS_KEYS:
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        return {ep for ep, day in ((4, "2026-12-28"), (5, "2027-01-04"), (6, "2027-01-11"))
                if today <= day}
    return set()


def mixed_story_order(aliases, season):
    return season == 6 and bool(aliases & {"miraculoustalesofladybugandcatnoir", "miraculoustalesofladybugcatnoir"})


def season_identity(title, season):
    # Use exact names, not the sorter's substring hints: a spin-off can share the prefix.
    aliases = title_keys(title)
    if season == 1 and aliases == {"urzila"}:
        aliases.add("urzila2026")
    if season == 1 and aliases & {"finaltable", "파이널테이블", "paineolteibeul"}:
        aliases.update({"finaltable", "파이널테이블", "paineolteibeul"})
    if aliases & OTHER_WAY_TITLES:
        aliases.update(OTHER_WAY_TITLES)
    if norm(title) in ORIGINAL_FIANCE_TITLES:
        aliases.update(ORIGINAL_FIANCE_TITLES)
    if season == 1 and aliases & LOCKDOWN_TITLES:
        aliases.update(LOCKDOWN_TITLES)
    totals = set()
    ranges = []
    # https://kaiju-no8.net/streaming/index_s1_soushuhen.html
    if season == 1 and norm(title) in sorter.NARUMI_KEYS:
        aliases.update(map(norm, sorter.NARUMI_SHORTS))
        totals.add(4)
    # https://en.wikipedia.org/wiki/Suzakinishi_the_Animation
    # https://www.crunchyroll.com/watch/GY1903Q2R/exciting-surprise
    if season == 1 and aliases & {"suzakinishitheanimation", "wagamamahighspec"}:
        totals.add(12)
    # https://www.iq.com/album/paw-palaces-2025-eyx28fpns9
    palace_titles = {"zijinyumiaofang", "pawspalaces", "pawandpalaces", "pawpalaces"}
    if season == 1 and aliases & palace_titles:
        aliases.update(palace_titles)
        totals.add(16)
    # https://en.wikipedia.org/wiki/Miraculous:_Tales_of_Ladybug_&_Cat_Noir_season_6
    # Different distributors use different orders: never infer gaps numerically.
    if mixed_story_order(aliases, season):
        aliases.update({"miraculoustalesofladybugandcatnoir", "miraculoustalesofladybugcatnoir"})
        totals.add(26)
    # https://tv.bluelock-pr.com/tv2nd/news/623/ ends the second season at 38.
    if season == 2 and "bluelock" in aliases:
        ranges.append((25, 38, 2, 24))
        totals.add(14)
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26467
    if season == 2 and "jujutsukaisen" in aliases:
        ranges.append((25, 47, 2, 24))
        totals.add(23)
    # https://jujutsukaisen.jp/news/20260109_07.php
    if season == 3 and "jujutsukaisen" in aliases:
        ranges.append((48, 59, 3, 47))
        totals.add(12)
    if season is None and norm(title) in NAMED_TOTALS:
        totals.add(NAMED_TOTALS[norm(title)])
        if norm(title) in HIGURASHI_GOU:
            aliases.update(HIGURASHI_GOU)
    key = "90dayfiance" if norm(title) in ORIGINAL_FIANCE_TITLES else norm(title)
    exact = SEASON_TOTALS.get((key, season))
    if exact:
        totals.add(exact)
    for number, total, names in INSTALLMENT_ALIASES:
        if number == season and aliases.intersection(names):
            aliases.update(names)
            totals.add(total)
    # These series have twelve episodes before S02. Only untagged releases
    # use the absolute range; explicit season tags retain their local number.
    if season == 2 and aliases & {"sonobisquedollwakoiwosuru", "seihantainakimitoboku",
                                  "tsuetotsuruginowistoria"} and len(totals) == 1:
        ranges.append((13, 12 + next(iter(totals)), 2, 12))
    # Official boxes: https://hotel-inhumans.com/blu-ray.html (requests 1-13 and 14-26).
    if norm(title) == "hotelinhumans" and season in (1, 2):
        ranges.extend(((1, 13, 1, 0), (14, 26, 2, 13)))
        totals.add(13)
    for needle, display, mapping, total in GLOBAL_ANIME_EPISODE_NUMBERING:
        keys = {norm(s) for s in [needle, display, *display.split(",")]}
        if needle == "tensei kizoku":
            # The Japanese release title itself contains a comma. S02 is 13-24.
            # https://kanteiskill.com/product/bd2
            keys.add("tenseikizokukanteiskilldenariagaru")
        if aliases & keys:
            aliases.update(keys)
            ranges.extend(mapping)
            if total and any(row[2] == season for row in mapping):
                totals.add(total)
    for names, number, total in KNOWN_WESTERN_SEASON_TOTALS:
        if number == season and aliases.intersection(names):
            aliases.update(names)
            totals.add(total)
    return aliases, ranges, totals


SUMMONER_MAIN = {"darksummonertodekiteiru", "imdatingadarksummoner"}
NIKKO_ARC = {"tougenankinikkokegonnotakihen", "tougenankinikkokegonfallsarc"}
KIMIAI = {
    "kimiai",
    "kimiwoaisurukiwanaitoittajikikoushakusamaganazekadekiaishitekimasu",
    "thedukessonclaimshewontlovemebutshowersmewithadoration",
    "thedukessonclaimshewontlovemeyetshowersmewithadoration",
}
ALICE_GEAR_TV = {"alicegearaegisexpansion", "alicegearaegisexpansion2023"}


def regular_files(title, season, files):
    if season == 1 and norm(title) in ALICE_GEAR_TV:
        # Keep episode zero on disk, outside the TV inventory (01-12).
        zero = re.compile(r"(?i)\[SubsPlease\] Alice Gear Aegis Expansion - 00 "
                          r"\(\d{3,4}p\) \[[a-f0-9]{8}\]")
        return [file for file in files if not zero.fullmatch(file.stem)]
    if season == 1 and title_keys(title) & SUMMONER_MAIN:
        short = re.compile(r"(?i)\[SubsPlease\] Dark Summoner to Dekiteiru - Omake Shorts - "
                           r"\d{2}(?:v\d+)? \(\d{3,4}p\) \[[a-f0-9]{8}\]")
        return [file for file in files if not short.fullmatch(file.stem)]
    if season == 1 and title_keys(title) & NIGEWAKA_TITLES:
        recap = re.compile(r"(?i)(?:\[Judas\] Nigewaka - S01E0?9\.5|"
                           r"\[Trix\] Nige Jouzu no Wakagimi - 09\.5 \(480p\) \[[a-f0-9]{8}\])")
        return [file for file in files if not recap.fullmatch(file.stem)]
    # TVDB 12115375 is special 0x38; retain unlabelled E23 for numbering review.
    if season != 26 or norm(title) != "imacelebritygetmeoutofhere":
        return files
    special = re.compile(r"(?i)^Im[. ]A[. ]Celebrity[. ]Get[. ]Me[. ]Out[. ]Of[. ]Here[. ]"
                         r"S26E23[. ]Coming[. ]Out(?:[. ]|$)")
    return [file for file in files if not special.match(file.stem)]


def check_segment_order(title, season, files, totals):
    # https://www.tvmaze.com/shows/66667/kiff/episodes uses individual
    # segments. Never apply that total to packages pairing two stories.
    if season == 2 and norm(title) == "kiff":
        anchors = {"01": "kiffhastosneeze", "27": "kiffandbarrysavehalfwaythereday",
                   "54": "kifflosesbarry"}
        matched = set()
        for file in files:
            part = re.fullmatch(r"kiffs02e(\d{2})(.+?)(?:480|720|1080|2160)p.*", norm(file.stem))
            if not part or re.search(r"e\d{2}", part[2]):
                return False
            if part[1] in anchors:
                if part[2] != anchors[part[1]]:
                    return False
                matched.add(part[1])
        if matched == anchors.keys():
            totals.add(54)
        return True
    # Only the OVA retains the leading underscore: https://www.b-ch.com/titles/3247/
    if season == 1 and norm(title) == "summer" and files and all(
            re.match(r"(?i)^_summer\.S01E\d+(?:\.|$)", file.stem) for file in files):
        totals.add(2)
    # Prime groups both six-episode installments: https://www.primevideo.com/detail/0LVKWL34PKL45I6KZD3XYMIW4X
    if season == 1 and norm(title) == "lockdownzonelevelx":
        stems = {norm(file.stem) for file in files}
        if all(any(stem.startswith("lockdownzonelevelx" + anchor) for stem in stems)
               for anchor in ("s01e07inheritance", "s01e12future")):
            totals.add(12)
        return True
    # TheTVDB's split segments differ from TVmaze (Put Down is 16 vs 21).
    # Only infer the two-part finale from this revival's matching aired order.
    if season != 4 or norm(title) != "mikejudgesbeavisandbutthead":
        return True
    anchors = set()
    for file in files:
        stem = norm(file.stem)
        if "s04e21" in stem and "putdown" in stem:
            return False
        for key in ("s04e20rescue6911", "s04e22dumbassesofwallstreet"):
            if key in stem:
                anchors.add(key)
    if len(anchors) == 2:
        totals.add(24)
    return True


def member_number(stem, season, aliases, ranges):
    if season == 2 and "gakkatsu" in aliases and stem.startswith("[Silent-Raws] Gakkatsu! 2nd Season - "):
        stem = re.sub(r" \(NHK-E 1280x720 x264 AAC\)$", "", stem)
    if season == 1 and "henkeishoujo" in aliases and stem.startswith("Transforming Girls - [Henkei Shoujo]"):
        match = re.fullmatch(
            r"Transforming Girls - \[Henkei Shoujo\] \(2017\) - S01E0([1-5]) - 00\1 - [A-Za-z]+ "
            r"\[WEBDL-1080p\]\[8bit\]\[x264\]\[AAC2\.0\]\[EN\+JA\]-S1PH3R", stem)
        return int(match[1]) if match else None
    # JTBC broadcast date distinguishes this release from the competition series.
    # https://tv.jtbc.co.kr/trailer/pr10011969/pm10072397/vo10951014/view
    if season == 1 and "파이널테이블" in aliases and stem == "파이널 테이블.E03.261031.720p-NEXT":
        return 3
    # These dual-audio releases use different numbering in the torrent and payload.
    if season == 1 and "welshshedar" in aliases:
        if stem in sorter.WELSH_SHEDAR_PAYLOADS:
            return sorter.WELSH_SHEDAR_PAYLOADS[stem]
    if season == 1 and "ozmafia" in aliases:
        episode = re.fullmatch(
            r"\[Ohys-Raws\] Ozmafia!! - (0[1-9]|1[01]|12 END) \(MX 1280x720 x264 AAC\)", stem)
        if episode:
            return int(episode[1][:2])
    deadfish = stem.startswith("[DeadFish] ")
    stem = re.sub(r"^\[[^]]+\]\s*", "", stem)
    if season == 1 and "elswordellady" in aliases:
        episode = re.fullmatch(
            r"Elsword᎓? El Lady - (0[1-9]|1[0-2]) "
            r"(?:ENG SUB \[HD\]\[720p\]\[AVC\]\[AAC\]|\[WEB 1080p(?:60)? VP9 OPUS\]\[[0-9A-F]{8}\])", stem)
        if episode:
            return int(episode[1])
    # A collision suffix identifies a copy, not an additional episode.
    stem = re.sub(r"(?i)(?<=\])\.dup-[0-9a-f]{12}$", "", stem)
    if season == 1 and aliases & LOCKDOWN_TITLES:
        # First cour singles include both names and an episode title, unlike the pack.
        single = re.fullmatch(
            r"(?i)Lockdown Zone: Level X \( Kankin Kuiki Level X \) - (0[1-6]) - "
            r"[a-z]+(?: [a-z]+)* \[1080p h264\]\[DDP2\.0\]", stem)
        if single:
            return int(single[1])
    if season == 1 and "tobeisami" in aliases:
        # Soldado uses both titles in the listing but just one in the payload.
        stem = re.sub(r"(?i)^Soar High! Isami \(Tobe! Isami\) - ", "Tobe! Isami - ", stem)
        single = re.fullmatch(r"(?i)(?:_Tobe!_Isami_(\d{2})_\[DVD\]|"
                              r"Tobe! Isami - (\d{2}) \[1080p\]\[WEB\])\[[0-9a-f]{8}\]", stem)
        if single:
            return int(single[1] or single[2])
    repeated = re.fullmatch(
        r"(?i)(.+?) - (\d{2,3}) \(S(\d{2})E(\d{2,3})\) "
        r"\(AMZN \d{3,4}p H264 E-AC3\) \[[0-9a-f]{8}\]", stem)
    if repeated:
        name, display, number, episode = repeated.groups()
        if norm(name) in aliases and int(number) == season and int(display) == int(episode):
            return int(episode)
        return None
    if season == 2 and "12saichicchanamunenotokimeki" in aliases:
        # The OAV and season one also have an Episode.07 release.
        tv = re.fullmatch(r"(?i)\.?12-Sai\.Chicchana\.Mune\.no\.Tokimeki\.S2\.Episode\."
                          r"(\d{2})\.\[\d+x\d+\]\.\[[0-9a-f]{8}\]", stem)
        if tv:
            return int(tv[1])
        release = re.fullmatch(r"(?i)12-sai\.: Chicchana Mune no Tokimeki 2nd Season - "
                               r"(\d{2})(?:v\d+)? \[720p\]\[AAC\]", stem)
        if release:
            return int(release[1])
    if season == 1 and "cyborgkurochan" in aliases:
        japanese = re.fullmatch(r"サイボーグクロちゃん\(1999\) 第(\d{2})話 「[^」]+」 \(WEB-record 640x480 x265\)", stem)
        if japanese:
            return int(japanese[1])
    if season == 1 and "kakegurui" in aliases:
        revised = re.fullmatch(r"(?i)Kakegurui - Episode (\d{2}) - English Subbed \(Revised\)", stem)
        if revised:
            return int(revised[1])
        stem = re.sub(r"(?i)^(Kakegurui - \d{2}(?:v\d+)? \[720p\])\[AAC\]$", r"\1", stem)
    if season == 2 and "radiant" in aliases:
        stem = re.sub(r"(?i)^Radiant - S02 - ", "Radiant S02 - ", stem)
    if aliases & NIGEWAKA_TITLES:
        if season == 2 and (absolute := re.fullmatch(r"(?i)Nigewaka - S02E(1[3-9]|2[0-4])", stem)):
            return int(absolute[1]) - 12
        if season == 1:
            stem = re.sub(r"(?i)^(Nige Jouzu no Wakagimi - \d{2})(?: v\d+)? "
                          r"\(WEB 1080p AV1 E-AC3\) \[Multi Subs\] ", r"\1 ", stem)
    # Accept S01E10-HDTV without also accepting ranges such as S01E09-10.
    explicit = re.fullmatch(r"(?i)(.+?)[ ._-]+S(\d{1,3})E(\d{1,4})(?:v\d+)?"
                            r"((?:(?:[ ._\[]|-HDTV\b).*)?)", stem)
    if explicit:
        name, number, ep, suffix = explicit.groups()
        if int(number) != season or re.search(r"(?i)S\d+E\d+", suffix):
            return None
        if season == 1 and any(first <= int(ep) <= last and s != 1 for first, last, s, _ in ranges):
            return None
        if re.match(r"(?i)[ ._-]+(?:E?\d{1,3}\b|E\d+)", suffix):
            return None
        if norm(name) not in aliases:
            return None
        mapped = sorter.global_anime_episode(stem) if season > 1 and ranges else None
        return mapped[3] if mapped and mapped[2] == season else int(ep)
    # Preserve exact release tags for season-specific matchers above (e.g. 12-sai).
    if deadfish:
        stem = re.sub(r"(?<=\[720p\])\[AAC\]$", "", stem)
        # These web series label every regular episode as an ONA.
        if season == 1 and aliases & {"wakeupgirlzoo", "akamegakilltheater"}:
            stem = re.sub(r" - ONA \[480p\]\[AAC\]$", " [480p]", stem)
        if season == 1 and aliases & {"doublecircle", "kaijuugirlsultrakaijuugijinkakeikaku",
                                      "henkeishoujo", "akamegakilltheater"}:
            stem = re.sub(r" - ONA(?= \[720p\]$)", "", stem)
        if season == 1 and "koitabitruetoursnanto" in aliases:
            stem = re.sub(r" - Special(?= \[720p\]$)", "", stem)
    plain = re.fullmatch(
        r"(?i)(.+?)\s+[-–—]\s+(\d{1,4})(?:\s*v\d+)?"
        r"(?:\s*(?:\[(?:[a-f0-9]{8}|MultiSub|Multiple Subtitles?|\d{3,4}p[^]]*)\]|\((?:CR )?\d{3,4}p\)))*"
        r"(?: \[JPN\])?", stem)
    if not plain:
        return None
    ep = int(plain[2])
    # DeadFish uses local numbers, Erai-raws uses absolute numbers even
    # though the enclosing torrent advertises episodes 01 through 12.
    if "teekyuu" in aliases and season in range(2, 10):
        numbered = re.fullmatch(r"(?i)Teekyuu? ([2-9])", plain[1])
        if numbered:
            if ep > 12:
                ep -= 12 * (season - 1)
            return ep if int(numbered[1]) == season and 1 <= ep <= 12 else None
    # Fansubs with an explicit season use local numbers, not the series offset.
    tagged = re.fullmatch(r"(?i)(.+?)\s+S(?:eason\s+)?(\d{1,3})", plain[1])
    if tagged:
        return ep if int(tagged[2]) == season and norm(tagged[1]) in aliases else None
    ordinal = re.fullmatch(r"(?i)(.+?)\s+(1st|2nd|3rd|[4-9]th)\s+Season", plain[1])
    if ordinal:
        return ep if int(ordinal[2][0]) == season and norm(ordinal[1]) in aliases else None
    if norm(plain[1]) not in aliases:
        return None
    if norm(plain[1]) in COCOA_HAWAII:
        return ep if season == 3 and 1 <= ep <= 12 else None
    if season == 2 and norm(plain[1]) == "idolish7secondbeat":
        return ep
    if ranges:
        mapped = {(s, ep - offset) for first, last, s, offset in ranges if first <= ep <= last}
        if len(mapped) != 1:
            return None
        number, local = mapped.pop()
        return local if number == season else None
    return ep if season == 1 or (season is None and norm(plain[1]) in NAMED_TOTALS) else None


def member_numbers(stem, season, aliases, ranges):
    if season is None and ROLLING_SHORTS in aliases:
        pair = re.fullmatch(
            r"\[DeadFish\] Rolling☆Girls: Chibi☆Rolling☆Girls Korokoro Gekijou - "
            r"(\d{2}) & (\d{2}) - Specials - Batch \[BD\]\[720p\]\[AAC\]", stem)
        if pair:
            first, last = map(int, pair.groups())
            if first % 2 and last == first + 1:
                return first, last
        return (None,)
    # ADN packages two consecutive shorts together, with or without the second E.
    if season == 1 and "yuusanchifromyuuhachi" in aliases:
        pair = re.fullmatch(r"(?i)Yuusanchi\.from\.Yuuhachi\.S01E(\d{2})-E?(\d{2})"
                            r"\.1080p\.ADN\.WEB-DL\.JPN\.AAC2\.0\.H\.264\.MSubs-ToonsHub", stem)
        if pair:
            first, last = map(int, pair.groups())
            return (first, last) if first % 2 and last == first + 1 else (None,)
    return (member_number(stem, season, aliases, ranges),)


def stalled(item, now):
    last = int(item.get("last_activity") or 0)
    # A magnet with no metadata never reaches stalledDL. Only flag an
    # empty, inactive owner for review; it still owns the episode in qB.
    waiting = (item.get("state") == "metaDL" and item.get("progress") == 0
               and item.get("size") == 0 and item.get("content_path") == ""
               and item.get("num_seeds") == 0 and item.get("dlspeed") == 0)
    return ((item.get("state") == "stalledDL" or waiting) and 0 < last <= now - 7 * 86400
            and 0 < int(item.get("added_on") or 0) <= now - 7 * 86400
            and item.get("progress", 1) < 1 and not item.get("dlspeed"))


def unrelated_short_title(name, aliases):
    # Apply only after exact episode parsing fails. A real pack, even with
    # compact numbering or punctuation between letters, must still veto recovery.
    if len(aliases) != 1:
        return False
    key = next(iter(aliases))
    if key == "from":
        return bool(re.match(
            r"(?i)^\[Judas\] (?:Kanata kara \(From Far Away|"
            r"Yowaki Max Reijou[^()]*\([^()]*I Accepted the Bet From My Cunning Fiance)\) \(Season \d+\)", name))
    if key not in {"er", "elle", "kin", "see", "you", "sanda"}:
        return False
    title = re.sub(r"^\s*(?:\[[^]]+\]\s*)*", "", name)
    if norm(title).startswith(key):
        return False
    letters = r"[\W_]*".join(key)
    return not re.search(r"(?:^|[\W_])" + letters +
                         r"(?=$|[\W_]|\d|s\d|season|e(?:p)?\d|complete|batch)", name, re.I)


def queue_coverage(queue, season, aliases, ranges, gaps, now):
    queued, protected = set(), set()
    archives = {}
    for item in queue:
        name = item["name"]
        normalized = item.get("_key") or norm(name)
        if not any(key in normalized for key in aliases):
            continue
        if aliases == {"summer"} and re.match(
                r"(?i)^(?:\[[^\]]+\]\s*)?A3!?\s*-\s*Season Spring (?:and|&) Summer\s*-\s*\d", name):
            continue
        stem = Path(name).stem if Path(name).suffix.lower() in sorter.VIDEO_EXTENSIONS else name
        numbers = member_numbers(stem, season, aliases, ranges)
        if None in numbers:
            if "teekyuu" in aliases and season in range(1, 10):
                pack = re.fullmatch(
                    r"\[Erai-raws\] Teekyuu ([2-9]) - 01 ~ 12 \[720p\]\[Multiple Subtitle\]", name)
                if pack and int(pack[1]) != season:
                    continue
            # A numbered spin-off is not an owner of an original-series gap.
            # Keep packs and combined titles subject to the usual review.
            if aliases == {"the1percentclub"} and re.fullmatch(
                    r"(?i)The[ ._-]+1[ ._-]+Percent[ ._-]+Club[ ._-]+AU[ ._-]+S\d{2}E\d{2}"
                    r"(?:[ ._-]+(?:\d{3,4}p|WEB-DL|HDTV|AAC2[ .]?0|H[ .]?264))*(?:-[a-z0-9]+)?", stem):
                continue
            if aliases == ORIGINAL_FIANCE_TITLES and re.fullmatch(
                    r"(?i)90[ ._-]+Day[ ._-]+Fianc[eé][: ._-]+The[ ._-]+Other[ ._-]+Way"
                    r"[ ._-]+S\d{2}E\d{2}(?:[ ._-]+(?:\d{3,4}p|x264|XviD)[ ._\w-]*)?", stem):
                continue
            if unrelated_short_title(name, aliases):
                continue
            explicit = sorter.parse_season_episode(name)
            if explicit and explicit[0] != season and not sorter.global_anime_episode(name):
                continue
            return dict(state="queue-review", hash=item.get("hash"))
        matched = gaps.intersection(numbers)
        if item.get("progress") == 1 and Path(item.get("content_path") or "").suffix.lower() == ".zip":
            for number in matched:
                archives[number] = item.get("hash")
            continue
        queued.update(matched)
        if matched and not stalled(item, now):
            protected.update(matched)
    # Wait for all owners: a separate video can satisfy the same episode.
    for number, digest in archives.items():
        if number not in queued:
            return dict(state="queue-review", hash=digest)
    return dict(state="checked", queued=queued, stalled=queued - protected)


def live_queue():
    rows = sorter.QbtClient().json("/api/v2/torrents/info")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("name") for row in rows):
        raise ValueError("Invalid qB ownership snapshot")
    return rows


def split_title(path):
    parts = re.split(r"(?i)\bS(\d{1,3})\b", path.name.split("[", 1)[0])
    if len(parts) == 1:
        title = parts[0].strip()
        # https://thetvdb.com/series/yowamushi-pedal/seasons/official/2
        if norm(title) == "yowamushipedalgranderoad2014":
            return title, 2
        return title, 1 if norm(title) in VERIFIED_FIRST_SEASONS else None
    return parts[0].strip(), int(parts[1]) if len(parts) == 3 else None


def trailing_aliases(path):
    # An alias after the season can veto recovery, not establish episode identity.
    parts = re.split(r"(?i)\bS\d{1,3}\b", path.name.split("[", 1)[0])
    if len(parts) != 2:
        return set()
    match = re.fullmatch(r"\s*(?:\d{4}\s*)?,\s*(.+)", parts[1])
    return title_keys(match[1]) if match else set()


SANTA_CLAUS = {"seishunbutayarouwasantaclausnoyumewominai", "rascaldoesnotdreamofsantaclaus"}
BUNNY_GIRL_S2 = SANTA_CLAUS | {"rascaldoesnotdreamofbunnygirlsenpai"}


def overlap_lookup_keys(season, aliases):
    # Only veto gap recovery. Legacy batches can use absolute numbering,
    # so these keys must not authorize per-file matches or moves.
    keys = set(aliases)
    # Main folders may also contain shorts. Never use the reverse lookup
    # or treat the main episode numbers as evidence of short coverage.
    if season == 1 and "darksummonertodekiteiruomakeshorts" in keys:
        keys.update(SUMMONER_MAIN)
    if season in (1, 2) and keys & NIKKO_ARC:
        keys.update(NIKKO_ARC)
    for number, names in (
        (1, {"003sevenmortalsins", "sevenmortalsins"}),
        (1, KIMIAI),
        (2, {"kaijuno8", "kaijuu8gou"}),
        (2, BUNNY_GIRL_S2),
        (2, {"hitorinoshita", "hitorinoshitatheoutcast"}),
        (5, {"goldenkamuy", "goldenkamuy2018"}),
    ):
        if season == number and keys & names:
            keys.update(names)
    return keys


def undated_lookup(path):
    # A year before Sxx is common in older libraries. Broaden only the
    # duplicate veto, never episode recognition, totals or auto-routing.
    title, season = split_title(path)
    if season and (match := re.fullmatch(r"(.+?) (?:19|20)\d{2}", title)):
        return {key for key in title_keys(match[1]) if len(key) >= 5}
    return set()


def batch_identity(path):
    # Release wrappers can veto a duplicate, but cannot establish a gap.
    match = re.fullmatch(
        r"(?i)\[Judas\] ([^()[\]]+) \(Season (0?[1-9]|[1-9]\d)\) "
        r"\[\d{3,4}p\](?:\[(?:HEVC x265 10bit|Eng-Sub)\])*", path.name)
    if match:
        return match[1], int(match[2])
    return None


def single_release(path):
    # Single-release directories can veto recovery, never establish ownership alone.
    if path.name.lower().endswith("-hhweb"):
        return re.fullmatch(
            r"(?i)(.+?) S(\d{2})E(\d{2,3}) 20\d{2} 1080p NF WEB-DL "
            r"(?:AAC2 0|DDP5 1(?: Atmos)?) H 264-HHWEB", path.name)
    if path.name.lower().endswith("-megusta"):
        return re.fullmatch(
            r"(?i)(.+?)[ ._]S(\d{2})E(\d{2,3})[ ._](?:.+[ ._])?"
            r"(?:720|1080)p[ ._]HEVC[ ._]x265-MeGusta", path.name)


def release_episodes(others):
    # Only narrow a veto if every peer is a single release, not a season tree.
    numbers = set()
    for path in others:
        release = single_release(Path(path))
        if not release:
            return set()
        numbers.add(int(release[3]))
    return numbers


def folder_index(folders):
    index = defaultdict(set)
    for path in folders:
        release = single_release(path)
        if release:
            index[norm(release[1])].add((path, int(release[2])))
            continue
        title, season = batch_identity(path) or split_title(path)
        # Old batch names can hide the season behind truncated codec tags.
        # Use this only to detect overlaps, never to authorize a move.
        if season is None:
            legacy = re.fullmatch(
                r"(?i)([^()[\]]+?) \(([^()[\]]+)\) \(Season (\d{2})\) "
                r"\[(?:BD|\d{3,4}p\]\[HEVC) S\3 \[\d+Ew\w+\](?:=.*)?", path.name)
            if legacy:
                title = f"{legacy[1]}, {legacy[2]}"
                season = int(legacy[3])
        keys = season_identity(title, season)[0] | trailing_aliases(path) | undated_lookup(path)
        if season is None and norm(title) == "youjosenkisagaoftanyatheevilmovie2019":
            # The first alias alone is the series title; the full folder is a film.
            keys.discard("youjosenki")
        if season is None:
            # A dated batch without Sxx can veto first-season recovery only.
            # Keep the original keys for explicitly mapped legacy collections.
            batch = re.fullmatch(r"(.+?) (?:19|20)\d{2} \[\d+Ew\w+\](?:=.*)?", path.name)
            if batch and len(norm(batch[1])) >= 5:
                index[norm(batch[1])].add((path, 1))
            repeated = re.fullmatch(r"hitorinoshitas(\d+)theoutcasts(\d+)", norm(path.name.split("[", 1)[0]))
            if repeated:
                if repeated[1] != repeated[2]:
                    continue
                season = int(repeated[1])
        for key in keys:
            index[key].add((path, season))
    return index


def alias_index(rows, season):
    if not season:
        return {}
    groups = defaultdict(set)
    for row in rows:
        if (row.get("active") == "yes" and row.get("mapping_type") == "alias_append"
                and row.get("season") in (None, "", "0", str(season), f"{season:02}")):
            canonical = row.get("canonical_title") or ""
            if canonical:
                groups[canonical].update(title_keys(canonical))
                if norm(row["alias"]):
                    groups[canonical].add(norm(row["alias"]))
    lookup = defaultdict(set)
    for group in groups.values():
        for key in group:
            lookup[key].update(group)
    return lookup


def expand_aliases(aliases, lookup):
    # Expand in place so the subsequent qB ownership check sees the same aliases.
    pending = list(aliases)
    while pending:
        extra = lookup.get(pending.pop(), set()) - aliases
        pending.extend(extra)
        aliases.update(extra)


BLEACH_WAR = {"bleachsennenkessenhen", "bleachthousandyearbloodwar"}


def alternate_seasons(season, keys):
    # Only the named arc is distributed as both S01 and S17, not plain Bleach.
    if season in (1, 17) and BLEACH_WAR.intersection(keys):
        other = 17 if season == 1 else 1
        return {alias: other for alias in BLEACH_WAR}
    # Full Gate E11 "Treasure Hunt at Tracen" is distributed as Umayuru S03E11.
    # https://www.youtube.com/watch?v=VWBUUK5plE4
    if season == 1 and "umayurufullgate" in keys:
        return {"umayuru": 3}
    if season == 3 and "umayuru" in keys:
        return {"umayurufullgate": 1}
    return {}


def season_overlaps(scope, season, aliases, folders):
    if not isinstance(folders, dict):
        folders = folder_index(folders)
    keys = overlap_lookup_keys(season, aliases) | undated_lookup(scope)
    others = {str(path) for alias in keys for path, s in folders.get(alias, ())
              if path != scope and (season is None or s in (None, season))}
    for alias, alternate in alternate_seasons(season, keys).items():
        others.update(str(path) for path, s in folders.get(alias, ())
                      if path != scope and s == alternate)
    # The arc was staged as its own S01 but the series uses S02. Only
    # veto recovery across those two labels for an exact arc alias.
    if season in (1, 2):
        others.update(str(path) for alias in keys & NIKKO_ARC
                      for path, s in folders.get(alias, ()) if path != scope and s in (1, 2))
    return others


def indexed_folders(keys):
    roots = (sorter.ANIME_STAGING, sorter.ANIME_FINAL, sorter.EASTERN_STAGING,
             sorter.EASTERN_FINAL, sorter.WESTERN_FINAL, sorter.ws_root_for(None),
             sorter.WESTERN_FINAL.parent / "_w2sort", sorter.EASTERN_MOVIE_ROOT)
    # The worker expects one JSON document, without the sorter's timing output.
    with PinnedPaths(roots) as pins, redirect_stdout(StringIO()):
        if not sorter.load_library_index([], keys):
            raise ValueError("No library snapshot")
        paths = [Path(row["path"]) for root in roots for row in sorter.indexed_children(root)
                 if int(row.get("is_dir") or 0) == 1]
        pins.recheck()
        return paths


VERIFIED_FIRST_SEASONS = {
    "coppelion",
    "magiarecordpuellamagimadokamagicamagiarecordmahoushoujomadokamagicagaiden",
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=24809
    "tanteiwamoushindeiruthedetectiveisalreadydead",
    "seihantainakimitobokuyouandiarepolaropposites",
    "tsuetotsuruginowistoriawindandsword",
    "nanatsunomakengashihaisuru",
    "worldwitcheshasshinshimasu",
    "mahoukakoukounoyuutousei",
    "hyoukennomajutsushigasekaiwosuberutheicebladesorcerershallruletheworld",
    "mahoutsukainoyometheancientmagusbride",
    "alicegearaegisexpansion2023",
    "ganbarenakamurakungoforitnakamurakun",
    "dekinnomogura2025",
    "blueorchestraaonoorchestra",  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26296
    "a3seasonspringsummer", "ichuhalfwaythroughtheidol", "hortensiasaga", "heionsedainoidatentachi",
}


COCOA_HAWAII = {"ameirococoainhawaii", "rainycocoainhawaii"}
INSTALLMENT_ALIASES = (
    # https://anilist.co/anime/99662
    (1, 12, {"elswordellady", "elswordeluiyeoin"}),
    # https://anilist.co/anime/20530/
    (1, 26, {"mahoushoujotaisen", "magicawars", "magicalgirlwars", "mahoushojotaisen"}),
    # https://anilist.co/anime/99582
    (1, 24, {"gurugurupetitanimegekijou", "gurugurupuchianimegekijou"}),
    # https://anilist.co/anime/20775/Akame-ga-Kill-Gekijou
    (1, 24, {"akamegakilltheater", "akamegakillgekijou", "akakilltheater"}),
    # https://anilist.co/anime/20816
    (1, 10, {"wakeupgirlzoo"}),
    # https://anilist.co/anime/20688
    (1, 13, {"kantokufuyukitodoki", "insufficientdirection"}),
    # https://anilist.co/anime/98045
    (1, 13, {"choushounentanteidanneo", "superboydetectiveneo"}),
    # https://anilist.co/anime/97589
    (1, 13, {"3nendgumiglassnokamen", "theglassmaskyear3classd"}),
    # https://anilist.co/anime/21079
    (1, 12, {"takamiyanasunodesu", "takamiyanasunodesuteekyuuspinoff"}),
    (3, 12, COCOA_HAWAII),  # https://anilist.co/anime/21797
    # https://www.justwatch.com/us/tv-show/henkei-shoujo/season-1
    (1, 5, {"henkeishoujo", "transforminggirls"}),
    # https://www.tvmaze.com/shows/21436/busou-chuugakusei-basket-army
    (1, 5, {"busouchuugakusei", "basketarmy", "busouchuugakuseibasketarmy"}),
    # https://aniphoria.com/anime/koitabi-true-tours-nanto/episodes
    (1, 6, {"koitabitruetoursnanto", "lovejourneytruetoursnanto"}),
    # https://anilist.co/anime/17147
    (2, 25, {"gakkatsu"}),
    # https://en.wikipedia.org/wiki/List_of_Teekyu_episodes
    *((n, 12, {"teekyuu", "teekyu", "てーきゅう"}) for n in range(1, 10)),
    *((season, 6, sorter.MAXTON_KEYS) for season in (2, 3)),
    (1, 6, sorter.BEYOND_BARS_KEYS),
    # https://www.netflix.com/title/82082996
    (1, 7, sorter.HIGH_KOREA_UNICODE_KEYS),
    *((1, total, set(map(norm, names))) for names, total in sorter.KOREAN_DRAMAS_2026),
    # Peacock counts Aftersun E28 and the reunion E36 in S08.
    # https://www.peacocktv.com/watch-online/tv/love-island-usa/7128307173688504112
    (8, 36, {"loveislandus", "loveislandusa"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29083
    (1, 12, {"iwamotosenpainosuisen", "recommendationsfromiwamotosenpai"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29117
    (1, 12, {"hanaorisan", "hanaorisanwatenseishitemokenkagashitai",
             "hanaorisanstillwantstofightinthenextlife"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29113
    (1, 12, {"otomekaijuu", "otomekaijuucarameliser", "kaijugirlcaramelise"}),
    # https://wetv.vip/zh-cn/play/mjyhfmr32iyqzjz
    (6, 26, {"hitorinoshita", "hitorinoshitatheoutcast"}),
    # https://www.iqiyi.com/a_1lds0jasuwt.html
    (2, 24, {"howdareyou", "chenghetitong"}),
    # https://thetvdb.com/series/full-time-magister/seasons/official/7
    (7, 12, {"quanzhifashi", "fulltimemagister"}),
    # https://www.tvmaze.com/shows/69453/reborn-as-a-vending-machine-i-now-wander-the-dungeon/episodeguide
    (3, 12, {"orejihanki", "jidouhanbaikiniumarekawattaorewameikyuuosamayou",
             "jidouhanbaikiniumarekawattaorewameikyuuwosamayou", "rebornasavendingmachineinowwanderthedungeon"}),
    # The previously unaired finale is E13, not an extra.
    # https://osomatsusan.com/osmt10th/news/detail/?id=1132994
    (4, 13, {"osomatsusan", "mrosomatsu"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28815
    (4, 16, {"classroomoftheelite", "youjitsu", "youkosojitsuryokushijoushuginokyoushitsue"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29066
    (1, 12, {"flamingdodgeballgirldanko", "honoonotoukyuujododgedanko", "honoonotoukyuujyododgedanko"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28837
    (1, 12, {"nigetsuri", "alwaysacatch", "nigashitasakanawaookikattagatsuriagetasakanagaookisugitaken"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29080
    (1, 13, {"reiwanodarasan", "darasanofthereiwaera"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29071
    (1, 12, {"tetsunabenojan", "ironwokjan"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29072
    (1, 12, {"oninohanayome", "theogresbride"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29128
    (1, 11, {"futsutsukanaakujodewagozaimasuga", "thoughiamanineptvillainess"}),
    # https://www.tvmaze.com/episodes/3584768/the-beginning-after-the-end-2x12-the-king-enrolls
    (2, 12, {"tbate", "thebeginningaftertheend", "saikyounoousamanidomenojinseiwananiosuru"}),
    # https://anime.magireco.com/story/ lists a separate special between 7 and 8.
    (2, 8, {"magiarecord"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=24505
    (2, 21, {"mairimashitairumakun", "welcometodemonschoolirumakun"}),
    # https://bisquedoll-anime.com/story/
    (2, 12, {"sonobisquedollwakoiwosuru", "mydressupdarling"}),
    # https://sh-anime.shochiku.co.jp/seihantai_anime/news/755
    (2, 13, {"seihantainakimitoboku", "youandiarepolaropposites", "seihantai"}),
    # https://www.wistoria-anime.com/episodes/
    (2, 12, {"tsuetotsuruginowistoria", "wistoriawandandsword", "wistoria"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29084
    (2, 12, {"sagaoftanyatheevil", "youjosenki"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29124
    (1, 12, {"drawthisthendie", "korekaiteshine", "koreshine"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=24311
    (1, 12, {"senyokunosigrdrifa", "warlordsofsigrdrifa"}),
    # https://www.crunchyroll.com/watch/G14U4MQ4X/wishing-to-become-human-someday
    (1, 12, {"bem", "bem2019"}),
    # https://www.primevideo.com/detail/0MAD5PLIRWKVKH3WX4IHVTE2HU
    (1, 15, {"nanatsunomakengashihaisuru", "reignofthesevenspellblades", "nanatsuma"}),
    # https://store.crunchyroll.com/products/world-witches-take-off-blu-ray-704400107290.html
    (1, 12, {"worldwitcheshasshinshimasu", "worldwitchestakeoff"}),
    # https://www.justwatch.com/us/tv-show/the-honor-at-magic-high-school/season-1
    (1, 13, {"mahoukakoukounoyuutousei", "thehonoratmagichighschool", "thehonorstudentatmagichighschool"}),
    # https://animecorner.me/db/anime/aoki-denshou-welsh-Shedar
    (1, 12, {"welshandshedar", "welshshedar", "aokidenshouwelshandshedar", "aokidenshouwelshshedar"}),
    # https://www.tvmaze.com/shows/90249/100-days-of-deception
    (1, 16, {"100daysofdeception", "100daysoflies"}),
    # https://www.tvmaze.com/shows/88082/where-the-mask-ends (30-episode streaming order)
    (1, 30, {"jiajinchai", "wherethemaskends"}),
    # https://www.moviezine.se/recensioner/fler-norrlandska-mord-i-snon-hos-netflix
    (2, 6, {"thearemurders", "theåremurders", "åremorden", "aremorden"}),
    # https://www.tvnz.co.nz/tvseries/europes-secret-christmas-markets
    (1, 2, {"europessecretchristmasmarkets", "europessecretchristmasmarkets2026"}),
    # https://thetv.jp/program/0001070339/plot/
    (1, 12, {"killblue", "killao"}),
    # https://www.tvguide.or.jp/db/anime/tongari/season1/episode13/
    (1, 13, {"tongariboushinoatelier", "witchhatatelier"}),
    # https://www.aniplex.co.jp/lineup/dandivine/products/detail/?id=5585
    (1, 12, {"juuoumujindandivine", "juuoubushindandivine", "dandivine"}),
    # https://yushakei-pj.com/episodes/
    (1, 12, {"yuushakei", "yuushakeinishosu", "sentencedtobeahero", "sentencedtobehero"}),
    # https://www.tbs.co.jp/tv/20261224_CAD9.html
    (2, 12, {"hyoukennomajutsushigasekaiwosuberu", "theicebladesorcerershallruletheworld", "hyouken"}),
    # https://mahoyome.jp/story/detail.html?id=1964
    (2, 24, {"mahoutsukainoyome", "theancientmagusbride"}),
    # https://www.iq.com/wiki/en_us/album/who-made-me-a-princess-2025-1m47mcr8vyh
    (1, 16, {"thefatedmagicalprincesswhomademeaprincess", "thefatedmagicalprincesswhomademeaprincess2025",
             "whomademeaprincess", "mofagongzhudexiaofannao"}),
    (1, 12, ALICE_GEAR_TV),  # https://www.b-ch.com/titles/8113/
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26620
    (1, 12, {"boushokunoberserk", "berserkofgluttony"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=10737 groups TV 01-13 in three videos.
    (1, 13, {"mangirl", "まんがーる"}),
    # https://en.wikipedia.org/wiki/Double_Circle_(web_series)
    (1, 6, {"doublecircle", "ダブルサークル"}),
    # https://www.anica.jp/anime/1140/kowabon
    (1, 13, {"kowabon", "こわぼん"}),
    # https://www.anica.jp/anime/1365/hagane-orchestra
    (1, 12, {"haganeorchestra", "はがねオーケストラ"}),
    # https://en.wikipedia.org/wiki/Vampire_Holmes
    (1, 12, {"vampireholmes", "ヴァンパイアホームズ"}),
    # https://www.anica.jp/anime/1298/ozmafia
    (1, 12, {"ozmafia", "オズマフィア"}),
    # https://en.wikipedia.org/wiki/Kaiju_Girls (first web season only)
    (1, 12, {"kaijuugirls", "kaijugirls", "kaijuugirlsultrakaijuugijinkakeikaku"}),
    # https://anilist.co/anime/177879/ (season one only)
    (1, 12, {"headstartatbirth", "0saijistartdashmonogatari", "0歳児スタートダッシュ物語"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27182 (01-13)
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27231 (14-26)
    (2, 26, {"kaminotou", "towerofgod", "kaminotoutowerofgod"}),
    # https://www.primevideo.com/detail/0H3LHAH096DIMVCYLP8HSAP8AM
    (1, 13, {"ganbarenakamurakungoforitnakamurakun", "ganbarenakamurakun", "goforitnakamurakun"}),
    # https://www.primevideo.com/detail/0LQKTL3NYE5BG5KIL9CCO4GEVL
    (1, 24, {"candycaries"}),
    # https://www.iq.com/album/celestial-bonds-2025-1mjy70ub4d5
    (1, 18, {"celestialbonds"}),
    # https://anilist.co/anime/166444
    (1, 16, {"chengyexiaohe", "tobewinner"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28126
    (1, 12, {"dekinnomogura", "dekinnomogura2025", "dekinnomoguratheearthboundmole"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26292
    (2, 24, {"mixmeiseistory"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29110
    (2, 12, {"magilumieremagicalgirlsinc"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28880
    (1, 11, {"ichijyomamankitsugurashi"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29060
    (1, 12, {"tenmakunojaadugar", "jaadugarawitchinmongolia", "jaadugar"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29086
    (2, 13, {"clevatess"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27063
    (1, 25, {"spiceandwolfmerchantmeetsthewisewolf"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29305
    (1, 12, {"shuironokamen", "thevermilionmask"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29292
    (1, 12, {"choujunchoujousenpai", "superpsychicpolicemanchojo"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29225
    (1, 12, {"fxsenshikurumichan", "fxfighterkurumichan"}),
    # https://animedepartment.com/ghostconcert/
    (1, 12, {"ghostconcertmissingsongs"}),
    # https://thetvdb.com/series/b-project-kodou-ambitious/allseasons/official
    (3, 12, {"bproject"}),
    # https://cf-vanguard.com/wordpress/wp-content/uploads/weekly_vg_20231010.pdf#page=12
    (3, 13, {"cardfightvanguardwilldress"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28841
    (1, 24, {"yominotsugai", "daemonsoftheshadowrealm"}),
    # https://thetvdb.com/series/mato-seihei-no-slave/seasons/official/2
    (2, 12, {"chainedsoldier", "matoseiheinoslave"}),
    # https://thetvdb.com/series/soar-high-isami
    (1, 50, {"soarhighisami", "tobeisami", "飛べイサミ"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=20607
    (1, 66, {"cyborgkurochan", "サイボーグクロちゃん"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28252
    (2, 21, {"blueorchestra", "aonoorchestra"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28068
    (2, 12, {"kakkounoiinazuke", "acoupleofcuckoos", "coupleofcuckoos"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27524
    (1, 12, {"kakegurui", "kakeguruicompulsivegambler"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27374
    (1, 12, {"365daystothewedding", "kekkonsurutte", "kekkonsuruttehontoudesuka"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26739
    (1, 12, {"7thtimeloop", "loop7kaimenoakuyakureijouwa"}),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28593
    (1, 24, {"elegyforthehenchmenfistofthenorthstar"}),
    # https://nigewaka.run/story/ lists 01-12 and 13-24, plus the 9.5 recap.
    (1, 12, NIGEWAKA_TITLES),
    (2, 12, NIGEWAKA_TITLES),
    # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28878
    (1, 12, {"tadaimaojamasaremasu", "pardontheintrusionimhome", "ただいまおじゃまされます"}),
    # https://www.tvmaze.com/shows/82402/mobile-suit-gundam-gquuuuuux/episodeguide
    (1, 12, {"mobilesuitgundamgquuuuuux", "gquuuuuux"}),
    # https://hotaru-anime.com/episodes/
    (1, 12, {"hotarunoyomeiri", "fireflywedding"}),
    # https://thetvdb.com/series/ugoku-neko-mukashi-banashi
    (1, 50, {"cattales", "ugokunekomukashibanashi"}),
    # https://thetvdb.com/series/a3-season-spring-summer/seasons/official/1
    (1, 12, {"a3seasonspringsummer", "a3seasonspringandsummer"}),
    # https://thetvdb.com/series/ichu-halfway-through-the-idol
    (1, 12, {"ichuhalfwaythroughtheidol", "ichu", "アイチュウ"}),
    # https://thetvdb.com/series/hortensia-saga/allseasons/official
    (1, 12, {"hortensiasaga", "hortensiasaga2021"}),
    # https://thetvdb.com/series/idaten-deities-in-the-peaceful-generation
    (1, 11, {"heionsedainoidatentachi", "theidatendeitiesknowonlypeace"}),
    (1, 24, {"mashincreatorwataru", "mashinsouzoudenwataru"}),  # https://www.wataru-anime.net/story/
    (2, 15, {"idolish7", "idolish7secondbeat"}),  # https://idolish7.com/aninana/story/second/?p=1375
)


SEASON_TOTALS = {
    ("coppelion", 1): 13,  # https://anilist.co/anime/9479
    **sorter.EXACT_WESTERN_TOTALS,
    (SAVANACLAW_TITLE, 2): len(SAVANACLAW_DATES),
    ("the1percentclub", 4): 15,  # https://www.tvmaze.com/seasons/180438/the-1-club-season-4/episodeguide
    ("presidentcurtis", 1): sorter.PRESIDENT_CURTIS_S01_TOTAL,
    ("falsememory", 1): 7,  # https://www.bilibili.com/bangumi/media/md23774118
    ("batwheels", 4): 9,  # https://www.hbomax.com/show/452d85bb-bb46-4f16-bc58-26e5391d200d/s4
    ("getjiro", 1): 10,  # https://www.tvmaze.com/shows/77795/get-jiro/episodeguide
    ("thedailylifeoftheimmortalking", 3): 12,  # https://www.primevideo.com/detail/0KFNGYTFUO4W871STAMZJZ56CY/
    # Local S01 is the first numbered season under the explicit Asatir 2 title.
    # https://manga.com.sa/news/manga-productions-has-launched-the-teaser-for-the-saudi-anime-series-asateer2-futures-folktales/
    ("asatir2mirainomukashibanashi", 1): 13,
    ("rentagirlfriend", 5): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28794
    ("lovelivesuperstar", 2): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=25662
    ("rockisaladysmodesty", 1): 13,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27884
    ("akanebanashi", 1): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28732
    ("blacktorch", 1): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=29116
    ("aloveotherthanyours", 1): 14,  # https://www.tvmaze.com/shows/91451/a-love-other-than-yours
    ("thehusband2026", 1): 12,  # https://www.disneyplus.com/en-nz/explore/articles/the-husband
    ("gyeolhonuiwanseong", 1): 12,
    ("beyondthebar", 1): 12,  # https://www.tvmaze.com/shows/85770/beyond-the-bar
    ("theromanoffs", 1): 8,  # https://www.primevideo.com/detail/0RJN9699FIGNF1P89GVO34ABBO
    ("buriedhearts", 1): 16,  # https://programs.sbs.co.kr/drama/buriedhearts/vod/84567/22000592070
    ("finaltable", 1): 12,  # https://www.primevideo.com/detail/0N3OHMS8K24DKH0IKMV9A7BS5U
    ("lollastonelaughingphilippines", 2): 6,  # https://www.primevideo.com/detail/0KJBDA1XBBCGLLRSIOAISFT4Y7
    ("betweensteps", 1): 12,  # https://www.hulu.com/series/between-steps-994e7dec-fcbd-416e-ab2e-b4de8cc6d154
    ("911nashville", 1): 18,  # https://www.tvmaze.com/shows/82759/9-1-1-nashville/episodeguide
    ("911lonestar", 5): 12,  # https://www.tvmaze.com/seasons/152341/9-1-1-lone-star-season-5
    ("andrewtatetoxicempire", 1): 4,  # https://www.hbomax.com/show/205d71fa-f5c5-46f7-80bd-b6350c107fa7/s1/e4-toxic-takedown/476d5de0-9146-482c-9e62-dd3554ecdcc3
    ("salishs12gamesofchristmas", 1): 4,  # https://www.justwatch.com/us/tv-show/salishs-12-games-of-christmas/season-1
    ("robandromeshvs", 9): 4,  # https://www.sky.com/watch/rob-and-romesh-vs/series-9
    ("lucyworsleyskeystothecastle", 1): 4,  # https://www.pbs.org/about/about-pbs/blogs/news/new-fourpart-series-lucy-worsleys-keys-to-the-castle-premieres-sundays-december-627/
    ("thekardashians", 8): 10,  # https://telly-tracker.com/episodes/Kf1BV/the-kardashians-2022-s08-e10-who-we-are
    ("thesplitup", 1): 6,  # https://www.primevideo.com/detail/0ITQQNIU79KRUNHRDYI9VX6XAC
    ("viennagame", 1): 6,  # https://www.hulu.com/series/5bd39bd1-01a0-4c7a-bb7a-c0eb4f2c7088?tab=episodes
    ("ijackwright", 2): 6,  # https://www.britbox.com/us/season/I_Jack_Wright_S2_10370808
    ("badmonkey", 1): 10,  # https://www.rottentomatoes.com/tv/bad_monkey/s01
    ("blacklightning", 3): 16,  # https://www.rottentomatoes.com/tv/black_lightning/s03
    ("cobrakai", 5): 10,  # https://www.rottentomatoes.com/tv/cobra_kai/s05
    ("criminalrecord", 1): 8,  # https://www.rottentomatoes.com/tv/criminal_record/s01
    ("criminalrecord", 2): 8,  # https://www.rottentomatoes.com/tv/criminal_record/s02
    ("dexteroriginalsin", 1): 10,  # https://www.rottentomatoes.com/tv/dexter_original_sin/s01
    ("doctorodyssey", 1): 18,  # https://www.rottentomatoes.com/tv/doctor_odyssey/s01
    ("dopethief", 1): 8,  # https://www.rottentomatoes.com/tv/dope_thief/s01
    ("downcemeteryroad", 1): 8,  # https://www.rottentomatoes.com/tv/down_cemetery_road/s01
    ("gangsoflondon", 3): 8,  # https://www.rottentomatoes.com/tv/gangs_of_london/s03
    ("100cooks", 1): 9,  # https://www.tvmaze.com/shows/91878/100-cooks/episodeguide (combined premiere)
    ("911didthekillercall", 2): 8,  # https://www.tvmaze.com/shows/86108/911-did-the-killer-call/episodeguide
    ("121212", 1): 8,  # https://images.apple.com/uk/tv-pr/originals/12-12-12/
    ("headgirl", 1): 6,  # https://www.classificationoffice.govt.nz/find-a-rating/quick-takes/head-girl/
    ("honey", 1): 6,  # https://www.comedy.co.uk/tv/honey-2026/episodes/1/6/
    ("judyjustice", 4): 120,  # https://www.primevideo.com/region/na/detail/0O5QWG1TIHVH9XIKJC9W841SBT
    ("billsincluded", 1): 6,  # https://www.radiotimes.com/tv/comedy/bills-included-bbc-rob-brydon-newsupdate/
    ("huntingalicebell", 1): 6,  # https://www.channel4.com/press/news/channel-4-announces-psychological-thriller-hunting-alice-bell-clapperboard-studios
    ("loveisblindsouthafrica", 1): 10,  # https://thetvdb.com/series/love-is-blind-south-africa/allseasons/official
    ("thegoldenlife", 1): 10,  # https://www.tvmaze.com/episodes/3838320/the-golden-life-1x10-tequila-for-world-peace
    ("beastgames", 1): 10,  # https://www.primevideo.com/detail/0TC47K49HUJK01R9FA42BAO22A
    ("beastgames", 2): 10,  # https://www.primevideo.com/detail/0F8CR7S83CZ72C99M2PCENII4H
    # https://www.tvmaze.com/shows/54401/blue-lights/episodeguide
    ("bluelights", 1): 6,
    ("bluelights", 2): 6,
    ("bluelights", 3): 6,
    ("bluelights", 4): 6,
    ("belair", 3): 10,  # https://www.peacocktv.com/watch-online/tv/bel-air/5827147521039228112/seasons/3
    ("mastercheftheprofessionals", 19): 21,  # https://www.bbc.co.uk/programmes/m0035mg9
    ("themarvellousminiatureworkshop", 2): 10,  # https://www.bbc.co.uk/programmes/m0033hnv
    ("bigbrotherus", 27): 39,  # https://www.paramountplus.com/shows/video/uPSqe5Ujg3Y0edKwMCixG_meHdXgMIT6/
    ("thealtruists", 1): 8,  # https://www.netflix.com/tudum/articles/the-altruists-cast-release-date-news
    ("thegildedage", 4): 8,  # https://press.wbd.com/us/media-release/hbo-releases-official-trailer-season-four-original-drama-series-gilded-age-debuting
    ("lilkev", 2): 10,  # https://www.paramountplus.com/sneak-peak/lil-kev-season-2-everything-you-need-to-know/
    ("avatarsevenhavens", 1): 13,  # https://www.paramountplus.com/sneak-peak/everything-you-need-to-know-about-avatar-seven-havens
    ("thunder3", 1): 12,  # https://www.animatetimes.com/news/details.php?id=1790665761
    ("yowayowasensei", 1): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28827
    ("humanbugdaigaku", 1): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=27668
    ("isekainonbirinouka", 2): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=28871
    ("12saichicchanamunenotokimeki", 2): 12,  # https://www.tvmaze.com/shows/14693/12-sai-chicchana-mune-no-tokimeki/episodeguide
    ("hypnosismicdivisionrapbattlerhymeanima", 2): 13,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26625
    ("isekaiwasmartphonetotomoni", 2): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26331
    ("kagenojitsuryokushaninaritakute", 2): 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=25927
    ("obeyme", 2): 12,  # https://www.tvmaze.com/shows/68441/obey-me/episodeguide (individual shorts)
    ("yowamushipedal", 5): 25,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=25811
    ("kancolle", 2): 8,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=25861
    ("major2nd", 2): 25,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=23752
    ("radiant", 2): 21,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=23020
    ("sparksoftomorrow", 1): 13,  # https://qr.netflix.com/bj-en/title/81698957
    ("tsurune", 2): 13,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=26050
    ("vinlandsaga", 2): 24,  # https://vinlandsaga.jp/bddvd/
    ("futurama", 14): 10,  # https://www.tvmaze.com/seasons/191017/futurama-season-14
    ("grimsburg", 3): 13,  # https://thetvdb.com/series/grimsburg/seasons/official/3
    ("bking", 1): 18,  # https://www.tvmaze.com/shows/90635/bking
    ("bladesoftheguardians", 2): 8,  # https://www.youtube.com/watch?v=KWkRc-scN8g
    ("darkmachinetheanimation", 1): 11,  # https://thetvdb.com/series/dark-machine-the-animation/seasons/official/1
    ("terrorman", 1): 8,  # https://thetvdb.com/series/tereomaen/seasons/official/1
    ("imacelebritygetmeoutofhere", 26): 22,
    ("kryptosavestheday", 1): 4,  # https://dcanimated.com/krypto-saves-the-day/
    ("oneroomta", 1): 7,  # https://www.viki.com/tv/41668c-one-room-
    ("cocomelonlane", 8): 3,  # https://thetvdb.com/series/cocomelon-lane/seasons/official/8
}


# Exact installment names, not season numbers inferred from trailing digits.
ROLLING_SHORTS = norm("Rolling☆Girls: Chibi☆Rolling☆Girls Korokoro Gekijou")
NAMED_TOTALS = {
    ROLLING_SHORTS: 12,  # https://anilist.co/anime/102077
    # The 2020 series was retitled Gou, not a reissue of the 2006 series.
    # https://en.wikipedia.org/wiki/Higurashi_When_They_Cry
    **dict.fromkeys(HIGURASHI_GOU, 24),
    "jashinchandropkickx": 12,  # https://www.justwatch.com/us/tv-show/drop-kick-on-my-devil/season-3
    "galtokyouryuu": 12,  # https://animestore.docomo.ne.jp/animestore/ci_pc?workId=23718
    "psychopass3": 8,  # https://psycho-pass.com/3rd/story/story.php
    "higurashinonakukoronisotsu": 15,  # https://higurashianime.com/news/article_0101.html
}


KNOWN_COVERAGE = "Local numbering covers known season total "
NO_SEASON = "No unique season; verify movie, special or series identity"
MOVIE_COVERAGE = "Single matching movie; episode coverage not applicable"
SPECIAL_COVERAGE = "One reviewed standalone special; not a numbered season"
# Exact release manifests for numbering only. Two Go! Go! 575 encodes cover
# the same bonus. Never use these numbers to recover gaps in a TV season.
SPECIAL_RELEASES = {
    "Yama no Susume, Encouragement of Climb, Kabette Kowakunai no Special 2013": {
        "[DeadFish] Yama no Susume: Kabette Kowakunai no? - 13 - Special [BD][720p][AAC].mp4": 68242341,
    },
    "Go! Go! 575, Meippai ni, Hajiketeru Special 2014": {
        "[DeadFish] Go! Go! 575 - 05 [720p][AAC].mp4": 67577456,
        "[DeadFish] Go! Go! 575: Meippai ni, Hajiketeru - Special [BD][720p][AAC].mp4": 70410992,
    },
    "Inugami-san to Nekoyama-san, A Hot Springs Trip with Nekoyama-san Special 2014": {
        "[DeadFish] Inugami-san to Nekoyama-san - 13 - Special [BD][720p][AAC].mp4": 56111940,
    },
    "Musashino!, Musasi-no A Bonus Special 2025": {
        "[ASW] Musashino! - 13 [1080p HEVC][FDD90EA6].mkv": 60547081,
    },
    "Recorder to Randoseru Mi☆, Recorder and Randsell Mi Special 2013": {
        "[DeadFish] Recorder to Randoseru Mi☆ - 13 - Special [BD][720p][AAC].mp4": 38308409,
    },
    "Wonder Egg Priority Special 2021": {
        "[Judas] Wonder Egg Priority - S01E13.mkv": 445969650,
    },
}

NUMBERED_SPECIALS = {
    "Teekyuu S02 Specials 2013": {
        "[DeadFish] Teekyuu 2: Senpai to Chokorēto Kōjō - 01 - OVA [BD][720p][AAC].mp4": 59201811,
        "[DeadFish] Teekyuu 2: Senpai to Chihiro no Kamikakushi - 02 - OVA [BD][720p][AAC].mp4": 59254256,
    },
    "Teekyuu S03 Specials 2014": {
        "[DeadFish] Teekyuu 3 - 01 - Special [BD][720p][AAC].mp4": 62475110,
        "[DeadFish] Teekyuu 3 - 02 - Special [BD][720p][AAC].mp4": 82198108,
    },
}
NUMBERED_SPECIAL_COVERAGE = "Reviewed specials complete; separate from TV episodes"

# One complete manifest per edition, never a union of the two releases.
# https://anilist.co/anime/20907/SteinsGate-Soumei-Eichi-no-Cognitive-Computing
COGNITIVE_COMPUTING = ("Steins;Gate Soumei Eichi no Cognitive Computing, "
                       "The Sagacious Wisdom of Cognitive Computing 2014 [4Ew0]")
STANDALONE_SETS = {
    COGNITIVE_COMPUTING + "=dup0.12GB": {
        "[Trix] Steins;Gate - Soumei Eichi no Cognitive Computing - 01 [1632B3E1].mkv": 26072210,
        "[Trix] Steins;Gate - Soumei Eichi no Cognitive Computing - 02 [63D868B5].mkv": 38134588,
        "[Trix] Steins;Gate - Soumei Eichi no Cognitive Computing - 03 [D9371AF9].mkv": 29058861,
        "[Trix] Steins;Gate - Soumei Eichi no Cognitive Computing - 04 [FBDAF734].mkv": 29427807,
    },
    COGNITIVE_COMPUTING + "=dup0.13GB": {
        "[DeadFish] Steins;Gate: Soumei Eichi no Cognitive Computing - 01v2 - ONA [720p][AAC].mp4": 30508247,
        "[DeadFish] Steins;Gate: Soumei Eichi no Cognitive Computing - 02 - ONA [720p][AAC].mp4": 32607600,
        "[DeadFish] Steins;Gate: Soumei Eichi no Cognitive Computing - 03 - ONA [720p][AAC].mp4": 34601780,
        "[DeadFish] Steins;Gate: Soumei Eichi no Cognitive Computing - 04 - ONA [720p][AAC].mp4": 36714325,
    },
}


REVIEWED_BATCHES = {
    # The EMBER release omits the series title. Never infer membership from
    # bare SxxExx numbers alone or use this exception for episode recovery.
    "Garo: Vanishing Line (2017) S01": (
        r"S01E(\d\d)-.+ \[([0-9A-F]{8})\]\.mkv",
        "FC3BF1B1 4486D66B 374252CE EE0BA89E 25EAAA8B F3ED88A8 6DCD4BED 664A72DE "
        "78A36CC1 80C99A93 C80EE988 ABD0AAEE B8171D0A D7264B69 44857945 96BFFED3 "
        "B8C0D7B0 EF468DFD A3611990 4AE49E8F 18E53582 79C5AA95 21552B83 508EB629",
    ),
    "K.O. Beast, KO Seiki Beast Sanjuushi, KO Century Beast Warriors OVA S01 1992": (
        r"KO_Century_Beast_(\d\d)\[10bit-h\.264-AAC\]\[SSP-Corp\]\[([0-9A-F]{8})\]\.mkv",
        "8B4AF7F6 2D7D5C18 BF85958A 21187104 82D1375F CF5DCF4D A5732BF5",
    ),
}


def reviewed_batch_total(title, files):
    name, _, marker = title.partition(" [")
    release = REVIEWED_BATCHES.get(name)
    if not release:
        return None
    pattern, labels = release
    expected = labels.split()
    if len(files) != len(expected) or not re.fullmatch(rf"{len(expected)}Ew(?:\d+|X|E)\]", marker):
        return None
    for ep, file in enumerate(sorted(files, key=lambda f: f.name), 1):
        match = re.fullmatch(pattern, file.name)
        if not match or int(match[1]) != ep or match[2] != expected[ep - 1]:
            return None
    return len(expected)
UNKNOWN_TOTAL = "Contiguous so far; authoritative total unknown"


def husband_2026_folder(title):
    return title.partition("[")[0].strip() == "The Husband, Gyeolhonui Wanseong S01 2026"


def episodes(title, files, queue_reader=None, scope=None, folder_reader=indexed_folders, *,
             on_gaps=None, duplicate_peer=None, peer_episodes=(), on_existing_gap=None):
    season = re.findall(r"(?i)\bS(\d{1,3})\b", title)
    prefix = re.split(r"(?i)\bS\d{1,3}\b", title.split("[", 1)[0])[0].strip()
    named = NAMED_TOTALS.get(norm(prefix)) if not season else None
    inferred = not season and norm(prefix) in VERIFIED_FIRST_SEASONS
    if len(season) != 1 and not named and not inferred:
        standalone = STANDALONE_SETS.get(title)
        if (standalone and not duplicate_peer and len(files) == len(standalone)
                and {f.name: f.stat().st_size for f in files} == standalone):
            return "completed", NUMBERED_SPECIAL_COVERAGE
        if (title == sorter.LADIES_SPECIALS and not duplicate_peer
                and len(files) == len(sorter.LADIES_SPECIAL_FILES)
                and {f.name for f in files} == sorter.LADIES_SPECIAL_FILES):
            return "completed", NUMBERED_SPECIAL_COVERAGE
        special = SPECIAL_RELEASES.get(prefix)
        if special and not duplicate_peer and re.fullmatch(
                r"\[1Ew(?:\d+|X|E)\](?:=dup\d+(?:\.\d+)?GB)?", title[len(prefix):].strip()):
            if len(files) == len(special) and {f.name: f.stat().st_size for f in files} == special:
                return "completed", SPECIAL_COVERAGE
        return "review", NO_SEASON
    number = int(season[0]) if season else (1 if inferred else None)
    aliases, ranges, totals = season_identity(prefix, number)
    if mixed_story_order(aliases, number):
        return "review", "Mixed episode orders; verify by story title"
    # Gift is also a standalone title. Bind the dated release to this bilingual season only.
    if number == 1 and {"gift", "gipeuteu"} <= aliases and re.search(
            r"(?i)\bS0?1\s+2026\s*$", title.partition("[")[0]):
        aliases.add("gift2026")
    # The sorter places the release year after the season, unlike both release groups.
    if husband_2026_folder(title):
        aliases.update(map(norm, sorter.HUSBAND_2026_TITLES))
        totals.add(SEASON_TOTALS[("thehusband2026", 1)])
    files = regular_files(prefix, number, files)
    if not check_segment_order(prefix, number, files, totals):
        return "review", "Conflicting segment order; match titles before gap recovery"
    if len(totals) > 1 or not files:
        return "review", "Conflicting season totals or empty folder"
    releases = set()
    if scope is not None:
        lookup = alias_index(sorter.manual_alias_rows(), number)
        expand_aliases(aliases, lookup)
        if not any(len(sorter.norm(key)) >= 5 for key in aliases):
            return "review", "Title too short for a scoped alias lookup"
        overlap_keys = overlap_lookup_keys(number, aliases | trailing_aliases(scope)) | undated_lookup(scope)
        # Search cross-season labels without treating them as same-season aliases.
        folders = folder_reader(overlap_keys | set(alternate_seasons(number, overlap_keys)))
        if scope not in folders:
            return "deferred", "Scope not found in title snapshot; refresh index before gap review"
        others = season_overlaps(scope, number, overlap_keys, folders)
        if duplicate_peer is not None:
            if others != {str(duplicate_peer)}:
                return "review", "Expected exactly the reviewed staging peer"
        elif others and not (releases := release_episodes(others)):
            if len(others) != 1 or not disjoint_predecessor(scope, Path(min(others))):
                return "review", f"Possible season overlap ({len(others)}); verify editions: {min(others)}"
    # Specials share the TV season number but must never drive TV gap recovery.
    name, _, marker = title.partition(" [")
    specials = NUMBERED_SPECIALS.get(name)
    if specials:
        if (not duplicate_peer and not releases and len(files) == len(specials)
                and re.fullmatch(rf"{len(specials)}Ew(?:\d+|X|E)\]", marker)
                and {f.name: f.stat().st_size for f in files} == specials):
            return "completed", NUMBERED_SPECIAL_COVERAGE
        return "review", "Special release manifest changed; verify separately from TV"
    reviewed = reviewed_batch_total(title, files)
    if reviewed and not duplicate_peer and not releases and (not totals or reviewed in totals):
        return "completed", f"{KNOWN_COVERAGE}{reviewed} (reviewed batch)"
    seen = set()
    for file in files:
        numbers = member_numbers(file.stem, number, aliases, ranges)
        if not all(numbers):
            return "review", f"Ambiguous title or numbering: {file.name}"
        seen.update(numbers)
    total = re.search(r"\[(?:[-,\d]+of)?(\d+)Ew", title)
    known = next(iter(totals), None)
    if known and total and int(total[1]) != known:
        return "review", f"Recorded total conflicts with known season total {known}"
    end = known or (int(total[1]) if total else max(seen))
    if not 1 <= min(seen) <= max(seen) <= end <= 5000:
        return "review", "Episode outside season range; check absolute numbering"
    gaps = sorted(set(range(1, end + 1)) - seen)
    if gaps and duplicate_peer is not None and peer_episodes:
        # A sibling can disprove a gap but never certify this folder complete.
        gaps = sorted(set(gaps) - set(peer_episodes))
        if not gaps:
            return "review", "Season split across staging folders; consolidate before promotion"
    if gaps:
        if named:
            return "review", f"Missing local episodes {gaps}; verify season aliases before qB recovery"
        if queue_reader is not None:
            queue = queue_reader()
            now = time.time()
            coverage = queue_coverage(queue, number, aliases, ranges, set(gaps), now)
            if coverage["state"] == "queue-review":
                return "review", "qB batch or numbering ambiguous; verify manifest before gap recovery"
            queued = coverage["queued"]
            hint = ""
            outstanding = (set(gaps) - queued) | coverage["stalled"]
            scheduled = outstanding & scheduled_holds(aliases, number, now)
            # A reviewed existing download can fill an internal gap without
            # extending the set of episodes eligible for new searches.
            if on_existing_gap is not None:
                internal = {ep for ep in gaps if min(seen) < ep < max(seen)}
                on_existing_gap(number, aliases, ranges, internal - queued - releases - scheduled)
            eligible = outstanding - releases - scheduled
            if not known:
                key = (norm(prefix), number)
                aired = AIRED_THROUGH.get(key, 0)
                dated = AIRED_EPISODES.get(key, ())
                first, last = min(seen), max(seen)
                eligible = {ep for ep in eligible if ep in dated or first < ep < last <= aired}
            if (known or eligible) and on_gaps is not None:
                excluded = outstanding - eligible
                hint = on_gaps(queue, number, aliases, ranges, eligible,
                               **({"excluded": excluded} if excluded else {})) or ""

            def display(values):
                return ",".join(map(str, sorted(values)[:40])) + ("..." if len(values) > 40 else "") or "none"

            schedule = f"scheduled: {display(scheduled)}; " if scheduled else ""
            return "review", (f"Unqueued: {display(set(gaps) - queued - scheduled)}; {schedule}qB: {display(queued)}; "
                              f"stalled 7d: {display(coverage['stalled'])}; "
                              f"{hint or 'verify library aliases and total'}")
        return "review", "Possible gaps (verify aliases, total and qB): " + ",".join(map(str, gaps[:40]))
    if not total and not known:
        return "review", UNKNOWN_TOTAL
    if known:
        return "completed", f"{KNOWN_COVERAGE}{known}"
    return "completed", "Local numbering covers recorded total; not a release-count verification"


def bound_receipt(db, original, info):
    hit = db.execute("""
        SELECT i.sha256,r.result FROM file_receipt_identities i JOIN receipts r ON r.hash=i.sha256
        WHERE i.path=? AND i.device=? AND i.inode=? AND i.size=? AND i.mtime_ns=? AND i.ctime_ns=?
    """, gate.stat_identity(original, info)).fetchone()
    if hit and gate.valid_cached_receipt(hit[1], hit[0], info.st_size):
        return hit


def record_english_hardsub(original, digest, percent):
    """Record a visually reviewed English dialogue sample, never infer it from a release group."""
    if not re.fullmatch("[a-f0-9]{64}", digest) or not 0 < percent < 100:
        raise ValueError("Expected reviewed SHA256 and sample percentage")
    database = gate.ROOT / "receipts.sqlite"
    with PinnedPaths([original]) as pins, sqlite3.connect(database.absolute().as_uri() + "?mode=rw", uri=True) as db:
        path = pins.resolve(original)
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or path.resolve(strict=True) != original:
            raise ValueError("Expected exact file path")
        db.execute("BEGIN IMMEDIATE")
        hit = bound_receipt(db, original, before)
        if not hit or hit[0] != digest:
            raise ValueError("Review does not match a current playback receipt")
        db.execute("""CREATE TABLE IF NOT EXISTS english_hardsubs (
            sha256 TEXT PRIMARY KEY, sample_percent INTEGER NOT NULL, reviewed_at REAL NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO english_hardsubs VALUES (?,?,?)", (digest, percent, time.time()))
        pins.recheck()
        if gate.stat_identity(original, before) != gate.stat_identity(original, path.stat()):
            raise ValueError("File changed during review")


def cached_probe(original, info):
    database = gate.ROOT / "receipts.sqlite"
    if not database.is_file():
        return None
    with sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True) as db:
        hit = bound_receipt(db, original, info)
        if hit:
            metadata = json.loads(hit[1])["probe"]
            metadata.pop("reviewed_english_hardsub", None)
            if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='english_hardsubs'").fetchone()
                    and db.execute("SELECT 1 FROM english_hardsubs WHERE sha256=?", (hit[0],)).fetchone()):
                metadata["reviewed_english_hardsub"] = True
            return metadata
    return None


def probe_metadata(original, file):
    before = file.stat()
    metadata = cached_probe(original, before)
    cached = metadata is not None
    if metadata is None:
        with file.open("rb") as stream:
            fd = stream.fileno()
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_streams",
                 "-show_format", "-of", "json", f"/proc/self/fd/{fd}"],
                capture_output=True, check=True, timeout=20, pass_fds=(fd,))
            metadata = json.loads(result.stdout)
    if gate.stat_identity(original, before) != gate.stat_identity(original, file.stat()):
        raise ValueError("File changed during check")
    return metadata, cached


def tracks(original, file):
    metadata, cached = probe_metadata(original, file)
    return (gate.subtitle_stream_summary(metadata)["english_subtitle_streams"],
            cached and metadata.get("reviewed_english_hardsub") is True)


def video_packet_end(file):
    """Max presentation end, not runtime. Decline truncated or incomplete timing."""
    with file.open("rb") as stream:
        fd = stream.fileno()
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "V:0",
             "-read_intervals", "%+#100001", "-show_entries", "packet=pts_time,duration_time",
             "-of", "csv=p=0", f"/proc/self/fd/{fd}"],
            pass_fds=(fd,), capture_output=True, check=True, timeout=60, text=True)
    if result.stderr:
        return None
    end = None
    for count, line in enumerate(result.stdout.splitlines(), 1):
        if count > 100000:
            return None
        try:
            pts, duration = map(float, line.split(",")[:2])
        except ValueError:
            return None
        if not math.isfinite(pts + duration) or duration <= 0:
            return None
        if end is None or pts + duration > end:
            end = pts + duration
    return end


def av_payload_hashes(file, streams):
    """Hash encoded packets only, not timestamps, codec headers or subtitle tracks."""
    tracks = [(s["index"], s["codec_type"][0]) for s in streams
              if s.get("codec_type") in ("video", "audio")]
    if not tracks or len({index for index, _ in tracks}) != len(tracks):
        raise ValueError("Missing or ambiguous media tracks")
    maps = [arg for index, _ in tracks for arg in ("-map", f"0:{index}")]
    with file.open("rb") as stream:
        fd = stream.fileno()
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
             "-i", f"/proc/self/fd/{fd}", *maps, "-c", "copy", "-f", "streamhash",
             "-hash", "sha256", "pipe:1"],
            pass_fds=(fd,), capture_output=True, check=True, timeout=180, text=True)
    rows = result.stdout.splitlines()
    if result.stderr or len(rows) != len(tracks):
        raise ValueError("Incomplete media payload hashes")
    hashes = {}
    for position, (index, kind) in enumerate(tracks):
        match = re.fullmatch(rf"{position},{kind},SHA256=([0-9a-f]{{64}})", rows[position])
        if not match or match[1] == hashlib.sha256(b"").hexdigest():
            raise ValueError("Invalid or empty media payload")
        hashes[str(index)] = match[1]
    return hashes


def edition_probe(original, *, video_timing=False, payloads=False):
    """Collect comparison evidence only; never issue a playback or cut verdict."""
    if not original.is_absolute() or ".." in original.parts:
        raise ValueError("Expected absolute media file")
    with PinnedPaths([original]) as pins:
        file = pins.resolve(original)
        if file.resolve(strict=True) != original or not file.is_file():
            raise ValueError("Expected regular media file without aliases")
        if video_timing or payloads:
            before = file.stat()
        metadata, cached = probe_metadata(original, file)
        timing = {}
        if video_timing:
            timing["video_packet_end"] = video_packet_end(file)
        if payloads:
            timing["av_payload_sha256"] = av_payload_hashes(file, metadata["streams"])
        if video_timing or payloads:
            if gate.stat_identity(original, before) != gate.stat_identity(original, file.stat()):
                raise ValueError("File changed during packet inspection")
        pins.recheck()
    # A late subtitle cue can extend the container past the video. Keep raw
    # Matroska timestamps distinct from ffprobe's stream duration in seconds.
    durations = []
    for stream in metadata.get("streams", []):
        if stream.get("codec_type") not in {"video", "audio", "subtitle"}:
            continue
        tags = stream.get("tags") or {}
        durations.append({"index": stream.get("index"), "type": stream["codec_type"],
                          "seconds": stream.get("duration"), "tag": tags.get("DURATION") or tags.get("duration")})
    return {"path": str(original), "source": "receipt" if cached else "ffprobe",
            "stream_durations": durations,
            **timing, **gate.receipt_stream_summary(metadata)}


def subtitles(scope, files, reviewed_tracks=None):
    uncertain = []
    sampled = 0
    remaining = dict(reviewed_tracks or {})
    unlabelled = 0
    for file in files:
        original = scope / file.name
        if file.name in remaining:
            from inspect_embedded_subtitle import reviewed_english
            selection = remaining.pop(file.name)
            if not isinstance(selection, list) or len(selection) != 2:
                raise ValueError("Expected a reviewed subtitle index and digest")
            metadata, _ = probe_metadata(original, file)
            streams = gate.subtitle_stream_summary(metadata)["subtitle_streams"]
            track = next((s for s in streams if s["index"] == selection[0]), None)
            if track and track["language"].lower() in ("", "und") and not track["title"]:
                unlabelled += 1
            elif not (track and track["forced"] and track["english"]):
                raise ValueError("Expected forced English or an unlabelled subtitle stream")
            reviewed_english(original, selection, metadata)
            continue
        streams, hardsub = tracks(original, file)
        if hardsub:
            sampled += 1
            continue
        if not any(not s["forced"] and not re.search(
                r"(?i)\b(signs?|songs?|forced|commentary|lyrics|karaoke)\b", s["title"]) for s in streams):
            uncertain.append(file.name)
    if remaining:
        raise ValueError("Reviewed subtitle file not in this scope")
    if uncertain:
        sample = ", ".join(uncertain[:3])
        return "review", f"Check hardsubs, sidecars or dialogue ({len(uncertain)}/{len(files)}): {sample}"
    if reviewed_tracks:
        flags = f"{len(reviewed_tracks)-unlabelled} forced flags"
        if unlabelled:
            flags += f", {unlabelled} unlabelled tracks"
        return "completed", (f"English coverage on {len(files)} videos; "
                             f"{flags} verified by dialogue, {sampled} hardsubs")
    if sampled:
        return "completed", f"English hardsub samples verified on {sampled}/{len(files)}; embedded English on {len(files)-sampled}"
    return "completed", "Embedded English tracks detected on all videos"


def image_only_screens(path, device, *, parent_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_dev != device:
            return False
        with os.scandir(fd) as entries:
            return all(entry.is_file(follow_symlinks=False)
                       and Path(entry.name).suffix.lower() in {".jpg", ".jpeg", ".png"}
                       and entry.stat(follow_symlinks=False).st_dev == device
                       for entry in entries)
    finally:
        os.close(fd)


NESTED_REVIEW = "Nested or non-regular content; check scope"


def checksum_only_batch(wrapper, device):
    """Accept one flattened release's checksum trio without opening any files."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(wrapper, flags)
    try:
        if os.fstat(fd).st_dev != device:
            return False
        names = os.listdir(fd)
        if len(names) != 1:
            return False
        stem = names[0]
        if not stat.S_ISDIR(os.stat(stem, dir_fd=fd, follow_symlinks=False).st_mode):
            return False
        batch = os.open(stem, flags, dir_fd=fd)
        try:
            if os.fstat(batch).st_dev != device:
                return False
            expected = {stem + ext for ext in (".ed2k", ".md5", ".sha256")}
            with os.scandir(batch) as entries:
                for entry in entries:
                    if (entry.name not in expected or not entry.is_file(follow_symlinks=False)
                            or entry.stat(follow_symlinks=False).st_dev != device):
                        return False
                    expected.remove(entry.name)
            return not expected and os.listdir(fd) == names
        finally:
            os.close(batch)
    finally:
        os.close(fd)


def flattened_extras(wrapper, stems, device):
    if re.fullmatch(r"\.qbt-[0-9a-f]{40}", wrapper.name):
        return checksum_only_batch(wrapper, device)
    stem = re.sub(r"^www\.UIndex\.org +- +", "", wrapper.name)
    if stem not in stems:
        return False
    fd = os.open(wrapper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_dev != device:
            return False
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.stat(follow_symlinks=False).st_dev != device:
                    return False
                if entry.name == stem + ".nfo" and entry.is_file(follow_symlinks=False):
                    continue
                if (entry.name != "Screens" or not entry.is_dir(follow_symlinks=False)
                        or not image_only_screens(entry.name, device, parent_fd=fd)):
                    return False
        return True
    finally:
        os.close(fd)


def single_movie(scope, files):
    if len(files) != 1:
        return False
    label = re.fullmatch(r"(.+) ((?:19|20)\d{2}) \[w(?:\d+|X|E)\]", scope.name)
    if not label:
        return False
    title, year = label.groups()
    root = scope.parent
    if root not in {sorter.WESTERN_SEQUELS_ROOT, sorter.EASTERN_MOVIE_ROOT} and not (
            root.parent == sorter.WESTERN_MOVIE_ROOT and
            sorter.western_movie_year_bucket_matches(root.name, int(year))):
        return False
    stem = files[0].stem
    if re.search(r"(?i)(?<!\w)(?:s\d{1,3}(?:e\d+)?|ep?\d+|season|episode|sample|trailer|extras?)(?!\w)",
                 stem.replace("_", " ")):
        return False
    # Require the release year immediately after the same title, not a sequel or a remake.
    release = re.fullmatch(r"(.+?)[ ._-]+\(?(\d{4})\)?(?:[ ._-]+(?:480|576|720|1080|2160)p\b.*)?",
                           stem, re.IGNORECASE)
    return bool(release and release[2] == year and norm(title) and norm(release[1]) == norm(title)
                and files[0].stat().st_size > 0)


def review(scope, lane, *, on_gaps=None, queue_reader=None, duplicate_peer=None, peer_episodes=(),
           on_existing_gap=None, minimum_videos=0, reviewed_tracks=None):
    # A subtitle receipt applies only to the selected leaf, never its parent season.
    batch = lane == "english-subtitles" and re.search(
        r"\[\d+Ew(?:\d+|X|E)\]", scope.parent.name)
    marked = re.search(r"\[[^]]*w[^]]*\]", scope.name)
    if not scope.is_absolute() or ".." in scope.parts or not (marked or batch):
        return "review", "Not a marked title directory; do not scan a library root"
    with PinnedPaths([scope]) as pins:
        path = pins.resolve(scope)
        if path.resolve(strict=True) != scope:
            return "review", "Unexpected scope alias"
        before = path.stat()
        files = []
        wrappers = []
        skipped_extras = False
        screens = None
        for item in path.iterdir():
            if item.is_symlink() or item.stat().st_dev != before.st_dev:
                return "review", NESTED_REVIEW
            if item.is_dir() and item.name.startswith(("www.UIndex.org ", ".qbt-")):
                wrappers.append(item)
                continue
            if lane == "english-subtitles" and item.name == "Screens" and item.is_dir():
                if not image_only_screens(item, before.st_dev):
                    return "review", "Unexpected content in Screens"
                screens = item
                continue
            if lane == "english-subtitles" and item.name == "Extras" and item.is_dir():
                skipped_extras = True
                continue
            if not item.is_file():
                return "review", NESTED_REVIEW
            if item.suffix.lower() in {".mkv", ".mp4", ".avi", ".m4v", ".webm", ".mov", ".ts", ".wmv"}:
                files.append(item)
        if not files:
            return "review", "No recognized videos; preserve existing inventory"
        files.sort()
        stems = {file.stem for file in files}
        if any(not flattened_extras(w, stems, before.st_dev) for w in wrappers):
            return "review", NESTED_REVIEW
        if lane == "episode-coverage" and wrappers:
            # A flattened batch may confirm coverage, but must not initiate recovery.
            result = episodes(scope.name, files, scope=scope, duplicate_peer=duplicate_peer)
            if result[0] != "completed" or not result[1].startswith(KNOWN_COVERAGE):
                return "review", NESTED_REVIEW
        elif lane == "episode-coverage" and not duplicate_peer and single_movie(scope, files):
            result = "completed", MOVIE_COVERAGE
        elif lane == "episode-coverage":
            result = episodes(scope.name, files, queue_reader or live_queue, scope,
                              on_gaps=on_gaps, duplicate_peer=duplicate_peer, peer_episodes=peer_episodes,
                              on_existing_gap=on_existing_gap)
        elif lane == "english-subtitles":
            if len(files) < minimum_videos:
                return "review", "Fewer videos than previous subtitle review; check scope"
            result = subtitles(scope, files, reviewed_tracks) if reviewed_tracks else subtitles(scope, files)
            # Adding a nested video does not change the season directory's mtime.
            if screens is not None and not image_only_screens(screens, before.st_dev):
                return "review", "Screens changed during subtitle check"
            if skipped_extras:
                result = "review", f"Main videos ({len(files)}): {result[1]}; Extras not checked"
        else:
            raise ValueError("Unknown lane")
        if any(not flattened_extras(w, stems, before.st_dev) for w in wrappers):
            return "review", NESTED_REVIEW
        pins.recheck()
        if gate.stat_identity(scope, before) != gate.stat_identity(scope, path.stat()):
            raise ValueError("Directory changed during check")
        return result


def disjoint_predecessor(scope, peer):
    # Only a complete absolute-numbered run can disambiguate an unseasoned sibling.
    title, season = split_title(scope)
    if season != 2 or peer.parent != scope.parent or not re.fullmatch(
            re.escape(title) + r" \[\d+(?:of_|E)w\w+\](?:=.*)?", peer.name):
        return False
    _, ranges, totals = season_identity(title, season)
    offsets = {offset for first, last, s, offset in ranges
               if s == season and first == offset + 1 and {last - offset} == totals}
    if len(offsets) != 1:
        return False
    offset = offsets.pop()
    release = re.compile(r"\[(?:HorribleSubs|SubsPlease)\] " + re.escape(title) +
                         r" - (\d{1,4})(?:v\d+)? (?:\[\d+p\]|\(\d+p\))(?: \[[A-Fa-f0-9]{8}\])?\.mkv")
    with PinnedPaths([peer, scope]) as pins:
        for directory, expected in ((peer, range(1, offset + 1)),
                                    (scope, range(offset + 1, offset + 1 + next(iter(totals))))):
            path = pins.resolve(directory)
            if path.resolve(strict=True) != directory:
                return False
            before = path.stat()
            numbers = []
            for item in path.iterdir():
                match = release.fullmatch(item.name)
                if not match or item.is_symlink() or not item.is_file() or item.stat().st_dev != before.st_dev:
                    return False
                numbers.append(int(match[1]))
            if sorted(numbers) != list(expected) or path.stat().st_mtime_ns != before.st_mtime_ns:
                return False
        pins.recheck()
    return True


def reviewed_stories(scope, path, stories):
    """Account for different distributor orders without inferring any numeric gaps."""
    if not isinstance(stories, dict) or not stories or set(stories) != {p.name for p in path.iterdir()}:
        raise ValueError("Story manifest does not match directory")
    ids, hashes = set(), set()
    receipts = (gate.ROOT / "receipts.sqlite").absolute().as_uri()
    with sqlite3.connect(receipts + "?mode=ro", uri=True) as db:
        for name, (size, story, digest) in stories.items():
            member = path / name
            info = member.lstat()
            if (not stat.S_ISREG(info.st_mode) or member.suffix.lower() not in sorter.VIDEO_EXTENSIONS
                    or info.st_size != size or size <= 0 or type(story) is not int
                    or not re.match(r"(?i)^Miraculous\.Tales\.Of\.Ladybug\.(?:and\.)?Cat\.Noir\.S06E\d{2}\.", name)):
                raise ValueError("Unexpected story member")
            hit = bound_receipt(db, scope / name, info)
            if not hit or hit[0] != digest or digest in hashes:
                raise ValueError("Missing, changed or repeated playback evidence")
            hashes.add(digest)
            ids.add(story)
    if ids != set(range(1, 27)):
        raise ValueError("Expected all 26 production stories")
    return f"Reviewed 26 production stories across {len(stories)} files; preserve editions"


def refresh_gap(database, scope, token=None, *, lane="episode-coverage", stories=None, reviewed_tracks=None):
    """Reconcile an existing gap report after direct arrivals, without recovery callbacks."""
    if lane not in {"episode-coverage", "english-subtitles"}:
        raise ValueError("Unsupported review lane")
    mode = "ro" if token is None else "rw"
    with sqlite3.connect(database.absolute().as_uri() + "?mode=" + mode, uri=True) as db:
        row = db.execute("""SELECT generation, reason FROM media_ops_followups
            WHERE scope=? AND lane=? AND state='review'""", (str(scope), lane)).fetchone()
        if not row:
            raise ValueError("No eligible gap review")
        generation, old = row
        sample = re.compile(r"Check hardsubs, sidecars or dialogue \((?P<missing>\d+)/(?P<total>\d+)\): ")
        sample_review = lane == "english-subtitles" and sample.match(old)
        if reviewed_tracks is not None and not (sample_review and isinstance(reviewed_tracks, dict) and reviewed_tracks):
            raise ValueError("Expected a nonempty track map for an existing subtitle review")
        if lane == "english-subtitles" and old != NESTED_REVIEW and not sample_review:
            raise ValueError("No stale nested subtitle review")
        # A failed search also becomes stale when qB owns all remaining gaps.
        recovery = re.fullmatch(
            r"Episode recovery: Unqueued: (\d+(?:,\d+)*); qB: none; stalled 7d: none; "
            r"No safe fresh cached source for E\d+(?:,E\d+)*", old)
        ambiguous = old.startswith("Ambiguous title or numbering: ")
        overlap = re.fullmatch(r"Possible season overlap \(1\); verify editions: (/.+)", old)
        if not (sample_review or overlap or recovery or ambiguous or old in (NESTED_REVIEW, UNKNOWN_TOTAL, NO_SEASON)
                or old.startswith("Unqueued: ")):
            raise ValueError("No eligible gap review")
        with PinnedPaths([scope], write=token is not None) as pins:
            path = pins.resolve(scope)
            before = gate.stat_identity(scope, path.stat())
            if overlap:
                # Require the same indexed peer; do not clear a vanished edition.
                peer = Path(overlap[1])
                if not disjoint_predecessor(scope, peer):
                    if token is not None:
                        raise ValueError("Overlapping seasons not resolved")
                    return dict(scope=str(scope), state="review", reason=old, outcome="held")
                state, reason = review(scope, lane, duplicate_peer=peer)
            elif sample_review:
                state, reason = review(scope, lane, minimum_videos=int(sample_review["total"]),
                                       reviewed_tracks=reviewed_tracks)
            else:
                state, reason = review(scope, lane)
            plan = dict(scope=str(scope), generation=generation, previous=old, reason=reason, state=state)
            if reviewed_tracks:
                if state != "completed":
                    # Keep the remaining files in review. A changed inventory or
                    # unrelated tag change cannot stand in for reviewed dialogue.
                    remaining = sample.match(reason)
                    if (state != "review" or not remaining or remaining["total"] != sample_review["total"]
                            or int(remaining["missing"]) < 1
                            or int(remaining["missing"]) + len(reviewed_tracks) != int(sample_review["missing"])):
                        raise ValueError("Partial dialogue review does not account for the change")
                plan["manifest"] = hashlib.sha256(json.dumps(reviewed_tracks, sort_keys=True).encode()).hexdigest()
            if stories is not None:
                if (lane != "episode-coverage" or not ambiguous or state != "review"
                        or reason != "Mixed episode orders; verify by story title"):
                    raise ValueError("Not an ambiguous mixed-order coverage review")
                reason = reviewed_stories(scope, path, stories)
                state = "completed"
                plan.update(reason=reason, state=state,
                            manifest=hashlib.sha256(json.dumps(stories, sort_keys=True).encode()).hexdigest())
            if lane == "english-subtitles":
                plan["lane"] = lane
            pins.recheck()
            if before != gate.stat_identity(scope, path.stat()):
                raise ValueError("Scope changed during review")
            eligible = state == "review" and reason.startswith("Unqueued: ")
            if old == NO_SEASON:
                eligible = state == "completed" and reason in (SPECIAL_COVERAGE, NUMBERED_SPECIAL_COVERAGE)
            elif overlap:
                eligible = state == "completed" and reason.startswith(KNOWN_COVERAGE)
            elif ambiguous:
                # A newly discovered peer is still a hold, not proof of episode coverage.
                deadfish = old.startswith("Ambiguous title or numbering: [DeadFish] ")
                eligible = stories is not None or (state == "review" and (
                    reason.startswith("Possible season overlap (") or (deadfish and reason.startswith("Unqueued: "))))
                if deadfish and state == "completed" and reason == NUMBERED_SPECIAL_COVERAGE:
                    eligible = True
                if state == "completed" and reason.startswith(KNOWN_COVERAGE) and reason.endswith(" (reviewed batch)"):
                    eligible = True
                if (state == "completed" and reason == KNOWN_COVERAGE + "4"
                        and scope.name.startswith(sorter.NARUMI_LABEL + " S01 ")):
                    eligible = True
                if (state == "completed" and husband_2026_folder(scope.name)
                        and reason == KNOWN_COVERAGE + str(SEASON_TOTALS[("thehusband2026", 1)])):
                    eligible = True
            elif recovery:
                scheduled = f"Unqueued: none; scheduled: {recovery[1]}; qB: none; stalled 7d: none; "
                eligible = state == "completed" or (eligible and bool(re.match(
                    r"Unqueued: none; qB: \d+(?:,\d+)*; stalled 7d: none; ", reason)
                    or reason.startswith(scheduled)))
            elif old.startswith("Unqueued: ") and state == "completed":
                eligible = reason.startswith(KNOWN_COVERAGE)
            if lane == "english-subtitles":
                remaining = sample.match(reason)
                eligible = state == "completed" or (state == "review" and remaining is not None)
                # Metadata alone cannot disprove previously reviewed dialogue.
                # Show the discrepancy without authorizing a stale overwrite.
                if (sample_review and remaining and not reviewed_tracks
                        and remaining["total"] == sample_review["total"]
                        and int(remaining["missing"]) > int(sample_review["missing"])):
                    eligible = False
            elif old in (NESTED_REVIEW, UNKNOWN_TOTAL):
                eligible = state == "completed" and reason.startswith(KNOWN_COVERAGE)
                if old == UNKNOWN_TOTAL and state == "review" and reason.startswith("Unqueued: "):
                    eligible = "; scheduled: " in reason
            if (lane == "episode-coverage" and old in (NO_SEASON, NESTED_REVIEW)
                    and state == "completed" and reason == MOVIE_COVERAGE):
                eligible = True
            if not eligible or reason == old:
                if token is not None:
                    raise ValueError("No changed, unambiguous gap report")
                return dict(plan, outcome="unchanged" if state == "review" and reason == old else "held")
            digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            if token is None:
                return dict(plan, outcome="changed", token=digest)
            if token != digest:
                raise ValueError("Review changed since preview")
            updated = db.execute("""UPDATE media_ops_followups SET state=?, reason=?, generation=generation+1,
                updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope=? AND lane=?
                AND state='review' AND generation=? AND reason=?""", (state, reason, str(scope), lane, generation, old))
            if updated.rowcount != 1:
                raise ValueError("Concurrent update to gap review")
            pins.recheck()
            db.commit()
            return dict(plan, applied=True)


def run_followup(on_gaps=None):
    if os.getenv("MEDIA_REVIEW_STDIN") == "1":
        job = json.load(sys.stdin)
        scope, lane = Path(job["Scope"]), job["Lane"]
    else:
        scope, lane = Path(os.environ["MEDIA_REVIEW_SCOPE"]), os.environ["MEDIA_REVIEW_LANE"]
    try:
        state, reason = review(scope, lane, on_gaps=on_gaps)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        state, reason = "deferred", f"Check mount, scope or probe before retry: {type(exc).__name__}"
    print(json.dumps({"state": state, "reason": reason}))


if __name__ == "__main__":
    if sys.argv[1:] in (["gap-plan"], ["gap-apply"], ["subtitle-plan"], ["subtitle-apply"]):
        lane = "english-subtitles" if sys.argv[1].startswith("subtitle-") else "episode-coverage"
        print(json.dumps(refresh_gap(Path(os.environ["MEDIA_OPS_DB"]), Path(os.environ["MEDIA_REVIEW_SCOPE"]),
                                     os.environ["MEDIA_REVIEW_TOKEN"] if sys.argv[1].endswith("-apply") else None,
                                     lane=lane, stories=json.loads(os.getenv("MEDIA_REVIEW_STORIES", "null")),
                                     reviewed_tracks=json.loads(os.getenv("MEDIA_REVIEW_TRACKS", "null")))))
    elif sys.argv[1:] == ["record-english-hardsub"]:
        record_english_hardsub(Path(os.environ["MEDIA_AUDIT_FILE"]), os.environ["MEDIA_REVIEW_SHA256"],
                               int(os.environ["MEDIA_SAMPLE_PERCENT"]))
    elif sys.argv[1:] == ["edition-probe"]:
        print(json.dumps(edition_probe(Path(os.environ["MEDIA_AUDIT_FILE"]),
                                       video_timing=os.getenv("MEDIA_VIDEO_TIMING") == "1",
                                       payloads=os.getenv("MEDIA_AV_PAYLOADS") == "1")))
    else:
        run_followup()

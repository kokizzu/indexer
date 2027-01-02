#!/usr/bin/env python3
"""Reconcile currently finished qBittorrent downloads with the media library.

The plan is deliberately narrow: only torrents that qBittorrent reports as
complete and whose local content is present are eligible for mutation.  The
apply mode consumes the exact TSV produced by plan mode.
"""

from __future__ import annotations

import csv
import errno
import filecmp
from functools import lru_cache
import hashlib
import http.cookiejar
import json
import os
import re
import sqlite3
import stat
import sys
import time
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPCookieProcessor, HTTPError, URLError, urlopen
SCRIPT_DIR = Path(__file__).resolve().parent
REPO = SCRIPT_DIR.parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from media_integrity_gate import (
    cached_digest_for_identity, cached_failure_for_identity, decode_profile,
    inspect_cached_receipt, preview_digest, stat_identity, verify as verify_media_integrity,
)
from media_mount_guard import PinnedPaths, preflight as preflight_media_mounts
from inspect_archive import installer_matches, suspicious_release
from media_library_roots import EASTERN_MOVIE_ROOT, WESTERN_MOVIE_ROOT, WESTERN_SEQUELS_ROOT, validate_qbt_destination


STATE_DIR = Path(os.environ.get("MEDIA_SORT_STATE_DIR", "state/media-sort/sorter"))
if not STATE_DIR.is_absolute():
    STATE_DIR = REPO / STATE_DIR
PLAN = STATE_DIR / "sort_finished_qbt_current_plan.tsv"
RESULTS = STATE_DIR / "sort_finished_qbt_current_results.tsv"
SELECTION = STATE_DIR / "sort_finished_qbt_current_selection.tsv"
INDEX_RECEIPTS_NAME = "sort_finished_qbt_current_index_receipts.tsv"
SORTER_STATE_DB = STATE_DIR / "sorter-state.sqlite"
QBT_HOLDS = REPO / "state/media-sort/qbt-holds.json"
_MANUAL_ALIAS_ROWS: list[dict[str, str]] | None = None

ANIME_FINAL = Path("/media/kyz/sshflashtor/_as")
QBT_TEMP_ROOT = ANIME_FINAL.parents[1] / "wd12tbB" / "dlTemp"
ANIME_STAGING = Path("/media/kyz/sshflashtor/_as-new")
EASTERN_FINAL = Path("/media/kyz/sshglashtor/_es")
EASTERN_STAGING = Path("/media/kyz/sshglashtor/_es2sort")
WESTERN_FINAL = Path("/media/kyz/sshhlashtor/_ws")
WESTERN_DOWNLOAD_ALIAS = Path("/media/kyz/Sea8TBG/Downloads/_ws2sort")

KNOWN_COMPLETED_FILM_ROUTES = (
    ("adastra", 2019, "western", "Ad Astra", ("Ad Astra",)),
    (
        "anatomyofafall", 2023, "western", "Anatomy of a Fall, Anatomie d'une chute",
        ("Anatomy of a Fall", "Anatomie d'une chute"),
    ),
    (
        "ballerinafromtheworldofjohnwick", 2025, "western",
        "Ballerina, From the World of John Wick",
        ("Ballerina", "Ballerina From the World of John Wick"),
    ),
    (
        "beavisandbuttheaddotheuniverse", 2022, "anime",
        "Beavis and Butt-Head Do the Universe",
        ("Beavis and Butt-Head Do the Universe", "Beavis and Butthead Do the Universe"),
    ),
    (
        "borat2subsequentmoviefilm", 2020, "western", "Borat Subsequent Moviefilm",
        ("Borat Subsequent Moviefilm", "Borat 2 Subsequent Moviefilm"),
    ),
    ("foolsgold", 2008, "western", "Fool's Gold", ("Fool's Gold", "Fools Gold")),
    (
        "indianajonesandthedialofdestiny", 2023, "western",
        "Indiana Jones and the Dial of Destiny",
        ("Indiana Jones and the Dial of Destiny",),
    ),
    ("jackassthemovie", 2002, "western", "Jackass The Movie", ("Jackass The Movie",)),
    ("jackass25", 2007, "western", "Jackass 2.5", ("Jackass 2.5",)),
    (
        "jurassicworldrebirth", 2025, "western", "Jurassic World Rebirth",
        ("Jurassic World Rebirth",),
    ),
    ("lahaine", 1995, "western", "La Haine", ("La Haine",)),
    ("thekissingbooth", 2018, "western_sequels", "The Kissing Booth", ("The Kissing Booth",)),
    (
        "portraitofaladyonfire", 2019, "western", "Portrait of a Lady on Fire",
        ("Portrait of a Lady on Fire",),
    ),
    (
        "spidermanbrandnewday", 2026, "western_sequels", "Spider-Man Brand New Day",
        ("Spider-Man Brand New Day", "Spider-Man 2026 Brand New Day"),
    ),
    (
        "the8yearengagement", 2017, "eastern", "The 8-Year Engagement, 8 Nen Goshi no Hanayome",
        ("The 8-Year Engagement", "The 8-Year-Old Bride", "8 Nen Goshi no Hanayome"),
    ),
    ("theraid", 2026, "eastern", "The Raid", ("The Raid",)),
    (
        "the8yearoldbride", 2017, "eastern", "The 8-Year Engagement, 8 Nen Goshi no Hanayome",
        ("The 8-Year Engagement", "The 8-Year-Old Bride", "8 Nen Goshi no Hanayome"),
    ),
    (
        "8nengoshinohanayome", 2017, "eastern", "The 8-Year Engagement, 8 Nen Goshi no Hanayome",
        ("The 8-Year Engagement", "The 8-Year-Old Bride", "8 Nen Goshi no Hanayome"),
    ),
    (
        "thefurthermisadventuresofcliffbooth", 2026, "western_sequels",
        "The Further Mis-Adventures of Cliff Booth",
        ("The Further Mis-Adventures of Cliff Booth", "Untitled Cliff Booth Movie"),
    ),
    (
        "starwarsthemandalorianandgrogu", 2026, "western",
        "Star Wars The Mandalorian and Grogu",
        ("Star Wars The Mandalorian and Grogu", "The Mandalorian and Grogu"),
    ),
    ("superman", 2025, "western", "Superman", ("Superman",)),
    ("thenakedgun", 2025, "western", "The Naked Gun", ("The Naked Gun",)),
    (
        "thesecretofnimh", 1982, "anime", "The Secret of NIMH",
        ("The Secret of NIMH", "Secret of NIMH"),
    ),
)
# https://thetvdb.com/series/president-curtis/seasons/official/1
PRESIDENT_CURTIS_S01_TOTAL = 10

# https://fremantle.com/news/5-locks-in-fremantles-wentworth-beyond-bars
BEYOND_BARS_TITLES = ("Wentworth Prison Beyond Bars", "Wentworth Halfway Home", "Wentworth Beyond Bars")
BEYOND_BARS_KEYS = frozenset(title.lower().replace(" ", "") for title in BEYOND_BARS_TITLES)
MAXTON_TITLES = ("Maxton Hall The World Between Us", "Maxton Hall Die Welt zwischen uns")
MAXTON_KEYS = frozenset(title.lower().replace(" ", "") for title in MAXTON_TITLES)
EXACT_WESTERN_TOTALS = {
    ("bluelights", 2): 6,  # https://www.rottentomatoes.com/tv/blue_lights/s02
    # https://www.primevideo.com/detail/0G88E4BE21TZA35FIJ8U6ZBKJW
    # https://www.primevideo.com/detail/0QLSFJPFR39IUZVB490POFMPZJ
    **{(key, season): 6 for key in MAXTON_KEYS for season in (2, 3)},
    # https://www.tvguide.co.uk/schedule/81a9542e-d764-5d8e-a986-246fb5907613/wentworth-prison-beyond-bars
    **{(key, 1): 6 for key in BEYOND_BARS_KEYS},
    ("90dayfiance", 8): 19,  # https://www.justwatch.com/us/tv-show/90-day-fiance/season-8
    ("annapigeon", 1): 10,  # https://pressroom.versantmedia.com/usa/shows/anna-pigeon/press-releases/usa-networks-new-original-drama-series-anna-pigeon-premiere
    ("boots", 1): 8,  # https://www.rottentomatoes.com/tv/boots/s01
    ("boarders", 2): 6,  # https://www.thebottleyard.com/boarders-returns-with-second-series-made-in-bristol/
    ("boarders", 3): 6,  # https://www.thebottleyard.com/first-look-boarders-series-three/
    ("bookish", 2): 6,  # https://corporate.uktv.co.uk/newsroom/teaser-released-for-hit-uandalibi-drama-bookish-ahead-of-return-this-summer
    ("colinfromaccounts", 3): 8,  # https://www.paramountplus.com/sneak-peak/everything-you-need-to-know-about-colin-from-accounts-season-3/
    ("diarrafromdetroit", 2): 8,  # https://www.paramountpressexpress.com/bet/shows/diarra-from-detroit/releases/?view=113046-summer-just-got-a-whole-lot-messier-paramount-debuts-trailer-and-key-art-for-season-two-of-diarra-from-detroit
    ("gethugelooksmaxxingtodeath", 1): 3,  # https://www.hulu.com/series/get-huge-looksmaxxing-to-death-ae0f0f99-4698-407b-bc04-00906774ec4b
    ("thetrialsofkarenread", 1): 3,  # https://www.netflix.com/title/81777231
    ("survivingearth", 1): 8,  # https://www.sky.com/watch/surviving-earth
    ("thetraitorsau", 3): 12,  # https://tv.apple.com/us/episode/episode-12/umc.cmc.4p5wcm9zzdihgouk9bzgb3big?showId=umc.cmc.5b7dd9kr2bthib8s0t0szsm0u
    ("urzila", 1): 6,  # https://watch.plex.tv/en-GB/show/urzila-1/season/1
}
KNOWN_WESTERN_SEASON_TOTALS = (
    (("supermanandlois", "supermanlois"), 1, 15),
)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".webm", ".m4v", ".mov", ".ts"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}
PREFERRED_GROUPS = {"ASW", "SubsPlease", "Trix", "Judas"}
NON_JUDAS_PREFERRED = {"ASW", "SubsPlease", "Trix"}
_LIBRARY_INDEX: tuple[dict[str, Any], ...] | None = None
_LIBRARY_INDEX_BY_PATH: dict[str, dict[str, Any]] = {}
_LIBRARY_INDEX_CHILDREN: dict[str, tuple[dict[str, Any], ...]] = {}
_LIBRARY_INDEX_VIDEOS: dict[str, tuple[dict[str, Any], ...]] = {}
_LIBRARY_INDEX_FRESHNESS: dict[str, bool] = {}
_FILESYSTEM_CHILD_DIRECTORIES: dict[str, tuple[Path, ...]] = {}
_EPISODE_SET_CACHE: dict[tuple[str, int, tuple[str, ...]], frozenset[int]] = {}
MEDIA_MOUNT_PREFLIGHT_ACTIVE = False
GLOBAL_ANIME_EPISODE_NUMBERING = (
    (
        # https://anilist.co/anime/199007/
        "zombie sagashitemasu",
        "Zombie Sagashitemasu, I'm Looking for a Zombie",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        # https://anilist.org/anime/tv/13777-paripi-koumei
        "paripi koumei",
        "Paripi Koumei, Ya Boy Kongming!",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        # https://animecorner.me/db/anime/the-legendary-hero-is-dead
        "yuusha ga shinda",
        "Yuusha ga Shinda!, The Legendary Hero Is Dead!",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        # https://my.worldacg.com/encyclopedia/anime.php?id=10356
        "yoku wakaru gendai mahou",
        "Yoku Wakaru Gendai Mahou, Modern Magic Made Simple",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        # https://www.hidive.com/series/1073
        "kinsou no vermeil",
        "Kinsou no Vermeil, Vermeil in Gold",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        # https://www.lastboss-anime.com/story/24.html
        "yasei no last boss ga arawareta",
        "A Wild Last Boss Appeared!, Yasei no Last Boss ga Arawareta!",
        ((1, 12, 1, 0), (13, 24, 2, 12)),
        12,
    ),
    (
        "black clover",
        "Black Clover",
        ((171, 183, 2, 170),),
        13,
    ),
    (
        "tensei kizoku",
        "Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World",
        ((1, 12, 1, 0), (13, 24, 2, 12), (25, 36, 3, 24)),
        12,
    ),
    (
        "kikansha no mahou",
        "Kikansha no Mahou wa Tokubetsu desu, A Returners Magic Should Be Special",
        ((1, 12, 1, 0), (13, 24, 2, 12)),
        12,
    ),
    (
        "chiramune",
        "Chiramune, Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle",
        ((1, 24, 1, 0),),
        24,
    ),
    (
        "kanata kara",
        "From Far Away, Kanata kara",
        ((1, 24, 1, 0),),
        24,
    ),
    (
        "shiotaiou no satou-san",
        "Shiotaiou no Satou-san ga Ore ni dake Amai, The Cold Sato-san is Only Sweet to Me",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        "ojisan wa kawaii mono ga osuki",
        "Ojisan wa Kawaii Mono ga Osuki, Uncle's Obsession with Cute Things",
        ((1, 12, 1, 0),),
        12,
    ),
    (
        "yowaki max",
        "Even Though I'm a Super Timid Noble Girl, I Accepted the Bet From My Cunning Fiance, "
        "Yowaki Max Reijou nanoni, Ratsuwan Konyakusha-sama no Kake ni Notte Shimatta",
        ((1, 12, 1, 0),),
        12,
    ),
)


def clean_text(value: Any) -> str:
    return str(value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def known_western_season_total(name: str, season: int) -> int | None:
    normalized = norm(name)
    for aliases, known_season, total in KNOWN_WESTERN_SEASON_TOTALS:
        if known_season == season and any(alias in normalized for alias in aliases):
            return total
    return None


def group_of(name: str) -> str:
    lower = name.lower()
    if "subsplease" in lower:
        return "SubsPlease"
    if "[asw]" in lower or lower.startswith("asw"):
        return "ASW"
    if "[trix]" in lower or lower.startswith("trix"):
        return "Trix"
    if "judas" in lower or lower.startswith("[judas]"):
        return "Judas"
    if "me gusta" in lower or "megusta" in lower:
        return "MeGusta"
    if "toonshub" in lower or "toonsub" in lower:
        return "ToonHub"
    return "Other"


def is_video(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS and not any(
        part.endswith(".!qB") or part.endswith(".qb!") for part in path.parts
    )


def iter_videos(path: Path) -> list[Path]:
    if path.is_file():
        return [path] if is_video(path) else []
    if not path.is_dir():
        return []
    try:
        return sorted((candidate for candidate in path.rglob("*") if is_video(candidate)))
    except OSError:
        return []


def iter_library_files(path: Path) -> list[Path]:
    if not path.is_dir():
        return []
    try:
        return sorted(
            candidate
            for candidate in path.rglob("*")
            if candidate.is_file()
            and candidate.suffix.lower() in VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS
            and not candidate.name.endswith(".!qB")
            and not candidate.name.endswith(".qb!")
        )
    except OSError:
        return []


def install_library_index(entries: Iterable[dict[str, Any]]) -> int:
    global _LIBRARY_INDEX, _LIBRARY_INDEX_BY_PATH, _LIBRARY_INDEX_CHILDREN, _LIBRARY_INDEX_VIDEOS, _LIBRARY_INDEX_FRESHNESS, _FILESYSTEM_CHILD_DIRECTORIES, _EPISODE_SET_CACHE
    rows = tuple(
        row for row in entries
        if str(row.get("path") or "") and str(row.get("dir") or "")
    )
    if not rows:
        _LIBRARY_INDEX = None
        _LIBRARY_INDEX_BY_PATH = {}
        _LIBRARY_INDEX_CHILDREN = {}
        _LIBRARY_INDEX_VIDEOS = {}
        _LIBRARY_INDEX_FRESHNESS = {}
        _FILESYSTEM_CHILD_DIRECTORIES = {}
        _EPISODE_SET_CACHE = {}
        return 0
    children: dict[str, list[dict[str, Any]]] = {}
    videos: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        parent = str(row["dir"])
        children.setdefault(parent, []).append(row)
        if int(row.get("is_dir") or 0) != 1 and str(row.get("ext") or "").lower() in VIDEO_EXTENSIONS:
            current = Path(str(row["path"])).parent
            root = Path(str(row.get("root") or "/"))
            while True:
                videos.setdefault(str(current), []).append(row)
                if current == root or current.parent == current:
                    break
                current = current.parent
    for values in children.values():
        values.sort(key=lambda row: str(row.get("base") or "").casefold())
    _LIBRARY_INDEX = rows
    _LIBRARY_INDEX_BY_PATH = {str(row["path"]): row for row in rows}
    _LIBRARY_INDEX_CHILDREN = {key: tuple(value) for key, value in children.items()}
    _LIBRARY_INDEX_VIDEOS = {key: tuple(value) for key, value in videos.items()}
    _LIBRARY_INDEX_FRESHNESS = {}
    _FILESYSTEM_CHILD_DIRECTORIES = {}
    _EPISODE_SET_CACHE = {}
    return len(rows)


def reset_library_index() -> None:
    install_library_index(())


def load_library_index(
    infos: Iterable[dict[str, Any]], title_hints: Iterable[str] | None = None,
) -> int:
    api_url = os.environ.get("MEDIA_OPS_URL", "").strip().rstrip("/")
    reset_library_index()
    if not api_url:
        return 0
    roots = {
        str(root)
        for root in (
            ANIME_FINAL, ANIME_STAGING, EASTERN_FINAL, EASTERN_STAGING,
            WESTERN_FINAL, WESTERN_FINAL.parent / "_ws2sort", WESTERN_FINAL.parent / "_w2sort",
            EASTERN_MOVIE_ROOT,
        )
    }
    anchors = []
    for info in infos:
        if is_hnime_scope(info):
            continue
        anchor = Path(str(info.get("content_path") or info.get("save_path") or ""))
        if not anchor.is_absolute() or ".." in anchor.parts:
            continue
        anchors.append(anchor)
        for parent in (anchor, *anchor.parents):
            if parent.name.casefold() == "downloads":
                roots.update(str(parent / name) for name in ("_ws2sort", "_w2sort"))
                break
    hints = {norm(str(hint)) for hint in (title_hints or ()) if len(norm(str(hint))) >= 5}
    # A renamed torrent can have a completely unrelated on-disk wrapper.
    # The title API returns whole top-level subtrees for matching basenames.
    exact = set()
    if hints:
        for anchor in anchors:
            top = next((p for p in (anchor, *anchor.parents) if str(p.parent) in roots), None)
            if top is None:
                continue
            key = norm(top.name)
            if any(hint in key for hint in hints):
                continue
            if 5 <= len(key) <= 256 and len(hints) < 512:
                hints.add(key)
            elif top.name == top.name.strip():
                exact.add(str(top))
    normalized_hints = sorted(hints)
    payload_data: dict[str, Any] = {"roots": sorted(roots)}
    if normalized_hints:
        payload_data["titleHints"] = normalized_hints
    payload = json.dumps(payload_data).encode("utf-8")
    started = time.perf_counter()
    request = Request(
        api_url + "/api/media-ops/library-snapshot",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=60) as response:
            response_body = response.read()
            result = json.loads(response_body.decode("utf-8"))
        entries = result.get("entries")
        if not isinstance(entries, list):
            raise QbtError("Indexer library snapshot did not include an entries list")
        legacy_full_snapshot = normalized_hints and "titleScoped" not in result
        if normalized_hints and result.get("titleScoped") is not True and not legacy_full_snapshot:
            raise QbtError("Indexer did not confirm the requested title-scoped library snapshot")
        if legacy_full_snapshot and not entries:
            raise QbtError("Legacy Indexer library snapshot was empty; refusing unscoped planning")
        total_bytes = len(response_body)
        if exact and not legacy_full_snapshot and entries:
            # Short or non-ASCII keys cannot be represented by titleHints.
            # Request only those paths, never an unscoped library root.
            missing = sorted(exact.difference(row["path"] for row in entries))
            for start in range(0, len(missing), 64):
                subset = missing[start:start + 64]
                query = Request(request.full_url, data=json.dumps({"roots": subset}).encode(),
                                headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(query, timeout=60) as response:
                    body = response.read()
                total_bytes += len(body)
                extra = json.loads(body).get("entries")
                if not isinstance(extra, list):
                    raise QbtError("Invalid exact-source snapshot")
                entries.extend(extra)
        count = install_library_index(entries)
        if count:
            mode = "clickhouse-full-compat" if legacy_full_snapshot else (
                "clickhouse-title" if normalized_hints else "clickhouse"
            )
            print(
                f"LIBRARY_INDEX mode={mode} entries={count} roots={len(roots)} "
                f"title_hints={len(normalized_hints)} response_bytes={total_bytes} "
                f"elapsed_s={time.perf_counter() - started:.3f}",
                flush=True,
            )
            return count
        raise QbtError("Indexer returned an empty library snapshot; refusing an incomplete filesystem fallback")
    except (HTTPError, URLError, OSError, ValueError, TypeError) as exc:
        raise QbtError(f"Indexer library snapshot unavailable; filesystem fallback is disabled: {type(exc).__name__}") from exc


def preflight_media_paths(paths: Iterable[str | Path], write: bool) -> list[dict[str, str]]:
    try:
        return preflight_media_mounts(paths, write)
    except RuntimeError as exc:
        raise QbtError(f"media mount preflight failed: {exc}") from exc


def qbt_media_paths(infos: Iterable[dict[str, Any]]) -> list[Path]:
    paths = {
        ANIME_FINAL, ANIME_STAGING, EASTERN_FINAL, EASTERN_STAGING,
        WESTERN_FINAL, WESTERN_FINAL.parent / "_ws2sort", WESTERN_FINAL.parent / "_w2sort",
        EASTERN_MOVIE_ROOT,
    }
    for info in infos:
        for key in ("save_path", "content_path"):
            value = Path(str(info.get(key) or ""))
            if value.is_absolute() and value != Path("/"):
                paths.add(value)
    return sorted(paths, key=str)


def qbt_content_paths(infos: Iterable[dict[str, Any]]) -> list[Path]:
    paths = {
        Path(str(info.get("content_path") or ""))
        for info in infos
        if Path(str(info.get("content_path") or "")).is_absolute()
    }
    return sorted(paths, key=str)


def row_media_paths(rows: Iterable[dict[str, str]]) -> list[Path]:
    paths: set[Path] = set()
    for row in rows:
        for key in ("source", "destination", "destination_dir", "rename_from", "cleanup_path"):
            value = Path(str(row.get(key) or ""))
            if value.is_absolute() and value != Path("/"):
                paths.add(value)
        for key in ("merge_sources",):
            paths.update(Path(value) for value in str(row.get(key) or "").split(";")
                         if value and Path(value).is_absolute() and Path(value) != Path("/"))
        for key in ("cleanup_extras", "batch_members", "batch_keeper_plan"):
            try:
                values = json.loads(row.get(key) or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(values, list):
                for value in values:
                    if not isinstance(value, dict):
                        continue
                    for candidate in (value.get("path"), value.get("source"), value.get("destination")):
                        item = Path(str(candidate or ""))
                        if item.is_absolute() and item != Path("/"):
                            paths.add(item)
    return sorted(paths, key=str)


def media_paths_in_data(value: Any) -> list[Path]:
    paths: set[Path] = set()
    if isinstance(value, dict):
        for item in value.values():
            paths.update(media_paths_in_data(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            paths.update(media_paths_in_data(item))
    elif isinstance(value, (str, Path)):
        path = Path(str(value))
        if path.is_absolute() and path != Path("/") and path.parts[:2] == ("/", "media"):
            paths.add(path)
    return sorted(paths, key=str)


def indexed_children(path: Path) -> tuple[dict[str, Any], ...]:
    return _LIBRARY_INDEX_CHILDREN.get(str(path), ())


def filesystem_child_directories(path: Path) -> tuple[Path, ...]:
    """Cache a shallow directory listing to reconcile post-apply index lag."""
    if not MEDIA_MOUNT_PREFLIGHT_ACTIVE:
        return ()
    key = str(path)
    cached = _FILESYSTEM_CHILD_DIRECTORIES.get(key)
    if cached is not None:
        return cached
    try:
        with os.scandir(path) as entries:
            result = tuple(
                Path(entry.path) for entry in entries
                if entry.is_dir(follow_symlinks=False)
            )
    except FileNotFoundError:
        result = ()
    _FILESYSTEM_CHILD_DIRECTORIES[key] = result
    return result


def indexed_entry(path: Path) -> dict[str, Any] | None:
    return _LIBRARY_INDEX_BY_PATH.get(str(path))


def indexed_path_is_fresh(path: Path) -> bool:
    key = str(path)
    if key in _LIBRARY_INDEX_FRESHNESS:
        return _LIBRARY_INDEX_FRESHNESS[key]
    row = indexed_entry(path)
    if row is None:
        _LIBRARY_INDEX_FRESHNESS[key] = False
        return False
    try:
        fresh = int(path.stat().st_mtime_ns // 1_000_000) == int(row.get("modifiedAt") or 0)
    except (OSError, TypeError, ValueError):
        fresh = False
    _LIBRARY_INDEX_FRESHNESS[key] = fresh
    return fresh


def indexed_videos(path: Path) -> tuple[dict[str, Any], ...]:
    return _LIBRARY_INDEX_VIDEOS.get(str(path), ())


def parse_episode(name: str, season: int | None = None) -> int | None:
    japanese_episode = re.search(r"第\s*0*(\d{1,3})\s*(?:話|回)", name)
    if japanese_episode:
        return int(japanese_episode.group(1))
    if "merryberrylove" in norm(name) and season in (None, 1):
        episode = re.search(r"\bEP\s*0*(\d{1,3})(?!\d)", name, flags=re.IGNORECASE)
        if episode:
            return int(episode.group(1))
    if "kusuriya no hitorigoto" in name.lower():
        absolute = re.search(r"kusuriya\s+no\s+hitorigoto\s*-\s*(\d{1,3})(?!\d)", name, re.I)
        if absolute:
            number = int(absolute.group(1))
            if 1 <= number <= 24:
                mapped_season, mapped_episode = 1, number
            elif 25 <= number <= 48:
                mapped_season, mapped_episode = 2, number - 24
            elif 49 <= number <= 72:
                mapped_season, mapped_episode = 3, number - 48
            else:
                return None
            return mapped_episode if season is None or season == mapped_season else None
    if "hotaru no yomeiri" in name.lower():
        absolute = re.search(r"hotaru\s+no\s+yomeiri\s*-\s*(\d{1,3})(?!\d)", name, re.I)
        if absolute:
            return int(absolute.group(1)) if season in (None, 1) else None
    if "toaru anbu no item" in name.lower():
        absolute = re.search(r"toaru\s+anbu\s+no\s+item\s*-\s*(\d{1,3})(?!\d)", name, re.I)
        if absolute:
            return int(absolute.group(1)) if season in (None, 1) else None
    mapped = global_anime_episode(name)
    if mapped is not None:
        _, _, mapped_season, mapped_episode, _ = mapped
        return mapped_episode if season in (None, mapped_season) else None
    patterns = []
    if season is not None:
        patterns.extend(
            [
                rf"s0*{season}\s*e\s*0*(\d{{1,3}})(?!\d)",
                rf"s0*{season}\D{{1,8}}0*(\d{{1,3}})(?!\d)",
            ]
        )
    patterns.append(r"s\d{1,3}\s*e\s*0*(\d{1,3})(?!\d)")
    for pattern in patterns:
        match = re.search(pattern, name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def parse_season_episode(name: str) -> tuple[int, int] | None:
    patterns = (
        r"s0*(\d{1,3})\s*e\s*0*(\d{1,3})(?!\d)",
        r"s0*(\d{1,3})\s*[-_. ]{1,8}\s*0*(\d{1,3})(?!\d)",
        r"(?<!\d)(\d{1,2})x0*(\d{1,3})(?!\d)",
    )
    for pattern in patterns:
        match = re.search(pattern, name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


# Exact dual-audio payloads whose numbering differs from the torrent name.
WELSH_SHEDAR_PAYLOADS = {
    "WELSH _ SHEDAR _ Ep. 8 _ Kitty Broth": 8,
    "WELSH _ SHEDAR _ Ep. 9 _ Applesauce": 9,
}


def parse_compact_episode(name: str, aliases: Iterable[str], season: int | None = None) -> int | None:
    if season == 1 and name.startswith("WELSH _ SHEDAR _ Ep. "):
        if any(norm(alias) == "welshshedar" for alias in aliases):
            return WELSH_SHEDAR_PAYLOADS.get(Path(name).stem)
    match = re.search(
        r"\s-\s0*(\d{1,4})(?:v\d+)?(?:\s+END)?(?=\s*(?:\(|\[|[-–—]\s*ONA\b|$))",
        name,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    normalized = norm(name)
    # Short titles must match the entire release title, never a substring.
    title = norm(re.sub(r"^\s*\[[^\]]+\]\s*", "", name[:match.start()]))
    for alias in aliases:
        key = norm(alias)
        if len(key) >= 7 and key in normalized:
            return int(match.group(1))
        if key and key == title and season in (None, 1) and group_of(name) in PREFERRED_GROUPS:
            return int(match.group(1))
    return None


def parse_marker(name: str) -> set[int]:
    matches = re.findall(r"\[([^\]]+)\]", name)
    if not matches:
        return set()
    payload = matches[-1]
    payload = re.split(r"of_|of\d+E|Ew|w", payload, maxsplit=1, flags=re.IGNORECASE)[0]
    if not re.fullmatch(r"[0-9,\-]+", payload):
        return set()
    if payload.isdigit():
        return set(range(1, int(payload) + 1))
    values: set[int] = set()
    for token in payload.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start, end = token.split("-", 1)
            if not start:
                start = "1"
            if start.isdigit() and end.isdigit():
                values.update(range(int(start), int(end) + 1))
        elif token.isdigit():
            number = int(token)
            if number > 0:
                values.add(number)
    return values


def episode_set(folder: Path, season: int, aliases: Iterable[str] = ()) -> set[int]:
    aliases = tuple(aliases)
    cache_key = (str(folder), season, aliases)
    cached = _EPISODE_SET_CACHE.get(cache_key)
    if cached is not None:
        return set(cached)
    values: set[int] = set()
    if _LIBRARY_INDEX is not None and indexed_path_is_fresh(folder):
        episode_names = [str(row.get("base") or "") for row in indexed_videos(folder)]
    else:
        episode_names = [path.name for path in iter_videos(folder)]
    for name in episode_names:
        episode = parse_episode(name, season)
        if episode is None:
            episode = parse_compact_episode(name, aliases, season)
        if episode is not None:
            values.add(episode)
    if not values:
        values.update(parse_marker(folder.name))
    _EPISODE_SET_CACHE[cache_key] = frozenset(values)
    return values


def format_episode_marker(
    episodes: Iterable[int], watch_state: str = "w0", total: int | None = None
) -> str:
    values = sorted(set(episodes))
    if not values:
        return f"[{watch_state}]"
    if total is not None and values == list(range(1, total + 1)):
        return f"[{total}E{watch_state}]"
    if total is not None and values == list(range(1, values[-1] + 1)):
        return f"[{values[-1]}of{total}E{watch_state}]"
    if total is None and values == list(range(1, values[-1] + 1)):
        return f"[{values[-1]}of_{watch_state}]"
    if len(values) == 1:
        value = values[0]
        if total is not None:
            return f"[{value}-{value}of{total}E{watch_state}]"
        return f"[{value}-{value}of_{watch_state}]"
    ranges: list[str] = []
    index = 0
    while index < len(values):
        start = values[index]
        end = start
        while index + 1 < len(values) and values[index + 1] == end + 1:
            index += 1
            end = values[index]
        if start == 1 and end > 1 and not ranges:
            ranges.append(f"-{end}")
        elif start == end and ranges:
            ranges.append(str(start))
        else:
            ranges.append(f"{start}-{end}")
        index += 1
    if total is not None:
        return f"[{','.join(ranges)}of{total}E{watch_state}]"
    return f"[{','.join(ranges)}of_{watch_state}]"


def folder_marker_metadata(name: str) -> tuple[int | None, str, str]:
    """Keep known season totals, watch state and suffixes when a folder grows."""
    for match in reversed(list(re.finditer(r"\[([^\]]+)\]", name))):
        token = match.group(1)
        if not re.search(r"\d", token) or not re.search(r"(?:of|Ew)", token, re.I):
            continue
        total_match = re.search(r"of(\d+)E", token, re.I)
        watch_match = re.search(r"(?:of(?:\d+E)?_?|E)(w[A-Za-z0-9]+)$", token, re.I)
        return (
            int(total_match.group(1)) if total_match else None,
            watch_match.group(1) if watch_match else "w0",
            name[match.end():],
        )
    return None, "w0", ""


def folder_base(name: str) -> str:
    return re.sub(r"\s+\[[^\]]*\].*$", "", name).strip()


def qbt_req_factory():
    base = os.environ.get("QBT_URL") or "http://localhost:12345"
    username = os.environ.get("QBT_USERNAME") or "admin"
    password = os.environ.get("QBT_PASSWORD") or ""
    credential_file = Path(os.environ.get("QBT_CREDENTIAL_FILE", "/tmp/movie-ops-qbt-credential"))
    if not password:
        try:
            password = credential_file.read_text(encoding="utf-8").strip()
        except OSError:
            password = ""
    timeout = float(os.environ.get("QBT_TIMEOUT") or 300)
    throttle = float(os.environ.get("QBT_THROTTLE_SECONDS") or 1)
    jar = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))

    def req(path, data=None):
        if data is not None and throttle:
            time.sleep(throttle)
        headers = {"Referer": base, "Origin": base}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(data).encode()
        return opener.open(Request(base + path, data=body, headers=headers), timeout=timeout)

    if password:
        req("/api/v2/auth/login", {"username": username, "password": password}).read()
    return req


class QbtError(RuntimeError):
    pass


class QbtClient:
    def __init__(self) -> None:
        self.req = qbt_req_factory()
        self._files_cache: dict[str, list[dict[str, Any]]] = {}
        self._files_calls = 0
        self._files_cache_hits = 0

    def reset_file_cache(self) -> None:
        self._files_cache.clear()
        self._files_calls = 0
        self._files_cache_hits = 0

    def invalidate_files(self, torrent_hash: str) -> None:
        self._files_cache.pop(torrent_hash.lower(), None)

    def request(self, method: str, endpoint: str, values: dict[str, Any] | None = None) -> str:
        validate_qbt_destination(endpoint, values)
        try:
            if method == "GET":
                url = endpoint
                if values:
                    joiner = "&" if "?" in url else "?"
                    url += joiner + urlencode({key: str(value) for key, value in values.items()})
                return self.req(url).read().decode("utf-8", errors="replace")
            target_key = {"/api/v2/torrents/add": "savepath",
                          "/api/v2/torrents/setLocation": "location"}.get(endpoint.split("?", 1)[0])
            if target_key:
                folder = Path(str((values or {}).get(target_key) or ""))
                if not folder.is_absolute() or ".." in folder.parts:
                    raise ValueError(f"qB requires an absolute {target_key}")
                # The daemon needs the original path, not this process's /proc fd.
                with PinnedPaths([folder], write=True) as pins:
                    pins.resolve(folder)
                    pins.recheck()
                    response = self.req(endpoint, values).read()
                    pins.recheck()
                    return response.decode("utf-8", errors="replace")
            if endpoint == "/api/v2/torrents/filePrio":
                self.invalidate_files(str((values or {}).get("hash") or ""))
            return self.req(endpoint, values or {}).read().decode("utf-8", errors="replace")
        except Exception as exc:  # repository helper exposes urllib errors directly
            raise QbtError(f"qBittorrent {method} {endpoint} failed: {exc}") from exc

    def json(self, endpoint: str, values: dict[str, Any] | None = None) -> Any:
        import json

        text = self.request("GET", endpoint, values)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise QbtError(f"qBittorrent returned non-JSON for {endpoint}: {text[:200]}") from exc

    def info(self, torrent_hash: str | None = None) -> list[dict[str, Any]]:
        values = {"hashes": torrent_hash} if torrent_hash else None
        result = self.json("/api/v2/torrents/info", values)
        if not isinstance(result, list):
            return []
        if torrent_hash:
            return [row for row in result if str(row.get("hash", "")).lower() == torrent_hash.lower()]
        return result

    def files(self, torrent_hash: str) -> list[dict[str, Any]]:
        key = torrent_hash.lower()
        cached = self._files_cache.get(key)
        if cached is not None:
            self._files_cache_hits += 1
            return [dict(entry) for entry in cached]
        self._files_calls += 1
        result = self.json("/api/v2/torrents/files", {"hash": key})
        files = result if isinstance(result, list) else []
        # Magnets return an empty list before metadata arrives. A selection
        # worker must poll qB again until it has a usable manifest.
        if files and all(row.get("name") for row in files):
            self._files_cache[key] = [dict(entry) for entry in files]
        return [dict(entry) for entry in files]

    def set_location(self, torrent_hash: str, location: Path) -> None:
        self.request(
            "POST",
            "/api/v2/torrents/setLocation",
            {"hashes": torrent_hash, "location": str(location)},
        )

    def rename_file(self, torrent_hash: str, old_path: str, new_path: str) -> None:
        for label, value in (("oldPath", old_path), ("newPath", new_path)):
            relative = Path(value)
            if (
                not value
                or relative.is_absolute()
                or ".." in relative.parts
                or "\\" in value
            ):
                raise ValueError(f"unsafe qB {label} file path: {value}")
        self.request(
            "POST",
            "/api/v2/torrents/renameFile",
            {"hash": torrent_hash, "oldPath": old_path, "newPath": new_path},
        )
        self.invalidate_files(torrent_hash)

    def delete(self, torrent_hash: str, delete_files: bool) -> None:
        endpoint = "/api/v2/torrents/delete"
        values = {"hashes": torrent_hash, "deleteFiles": "true" if delete_files else "false"}
        if not delete_files:
            self.request("POST", endpoint, values)
        else:
            def payload_paths() -> list[Path]:
                rows = self.info(torrent_hash)
                if len(rows) != 1 or rows[0].get("state") == "moving":
                    raise QbtError("missing, ambiguous or moving qB payload")
                paths = [Path(rows[0].get(key) or "") for key in ("save_path", "content_path")]
                if any(not p.is_absolute() or ".." in p.parts or p == Path("/") for p in paths):
                    raise QbtError("unsafe qB payload path")
                return paths

            # A Downloads symlink can target another volume. Guard both
            # logical paths and their resolved locations through the POST.
            paths = payload_paths()
            with PinnedPaths(paths, write=True) as pins:
                pinned = [pins.resolve(p) for p in paths]
                if payload_paths() != paths or [pins.resolve(p) for p in paths] != pinned:
                    raise QbtError("qB payload path changed before deletion")
                pins.recheck()
                self.request("POST", endpoint, values)
                pins.recheck()
        self.invalidate_files(torrent_hash)


@dataclass(frozen=True)
class Rule:
    key: str
    kind: str
    root: Path
    display: str
    aliases: tuple[str, ...]
    season: int | None = None
    episode: int | None = None
    big: bool = False
    year: int | None = None
    total: int | None = None
    episodes: tuple[int, ...] = ()


def ws_root_for(_source: Path) -> Path:
    # Never inherit a western bucket from the incoming path: old/stale source
    # paths may be rooted on the wrong mount.
    return WESTERN_FINAL.parent / "_ws2sort"


def western_movie_year_bucket_matches(name: str, year: int) -> bool:
    year_text = str(year)
    return name in {
        f"_w{year_text}",
        f"_w{year_text[:3]}x",
        f"_w{year_text[:2]}xx",
    }


def under_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def loose_episode(name: str) -> tuple[int, int] | None:
    match = re.search(r"\s[-–—]\s*0*(\d{1,4})(?:v\d+)?(?:\s|$)", name, flags=re.IGNORECASE)
    if match:
        return 1, int(match.group(1))
    return None


def global_anime_episode(name: str) -> tuple[str, tuple[str, ...], int, int, int | None] | None:
    """Map a known anime's absolute release number to its season-local episode."""
    loose = loose_episode(name)
    parsed = parse_season_episode(name)
    if loose is None and parsed is None:
        return None
    # Some releases tag the correct season but retain the series-wide episode.
    # Require the exact alias, a known local ceiling and a matching season range.
    if loose is None and parsed[0] > 1:
        title = re.split(r"(?i)s\d+e\d+", re.sub(r"^\[[^]]+\]\s*", "", name), maxsplit=1)[0]
        for needle, display, ranges, total in GLOBAL_ANIME_EPISODE_NUMBERING:
            if not total or parsed[1] <= total or norm(title) != norm(needle):
                continue
            for first, last, season, offset in ranges:
                local = parsed[1] - offset
                if season == parsed[0] and first <= parsed[1] <= last and 1 <= local <= total:
                    canonical, aliases = known_anime_aliases(display)
                    return canonical, aliases, season, local, total
        return None
    number = loose[1] if loose is not None else parsed[1]
    normalized = norm(name)
    for needle, display, ranges, total in GLOBAL_ANIME_EPISODE_NUMBERING:
        canonical, aliases = known_anime_aliases(display)
        title_keys = {norm(needle), norm(canonical), *(norm(alias) for alias in aliases)}
        if not any(key and key in normalized for key in title_keys):
            continue
        for first, last, season, offset in ranges:
            if first <= number <= last:
                return canonical, aliases, season, number - offset, total
        return None
    return None


def global_anime_season_total(name: str, season: int) -> int | None:
    normalized = norm(name)
    for needle, display, ranges, total in GLOBAL_ANIME_EPISODE_NUMBERING:
        canonical, aliases = known_anime_aliases(display)
        title_keys = {norm(needle), norm(canonical), *(norm(alias) for alias in aliases)}
        if any(key and key in normalized for key in title_keys) and any(
            mapped_season == season for _, _, mapped_season, _ in ranges
        ):
            return total
    return None


def display_title(name: str) -> str:
    text = re.sub(r"^\s*(?:\[[^]]*\]\s*)+", "", name)
    text = text.replace(".", " ").replace("_", " ")
    text = re.sub(r"\[\s*(S\d{1,3})\s*\]", r" \1 ", text, flags=re.IGNORECASE)
    episode_match = re.search(r"S\d{1,3}\s*E\d{1,4}", text, flags=re.IGNORECASE)
    if episode_match:
        text = text[: episode_match.start()]
    else:
        season_match = re.search(
            r"\b(?:S\s*0*\d{1,3}|Season\s*0*\d{1,3})\b",
            text,
            flags=re.IGNORECASE,
        )
        if season_match:
            text = text[: season_match.start()]
        else:
            batch_match = re.search(r"\(\s*\d{1,3}\s*[-–—]\s*\d{1,3}\s*\)", text)
            if batch_match:
                text = text[: batch_match.start()]
            else:
                loose_match = re.search(r"\s[-–—]\s*0*\d{1,3}(?:\s|$)", text)
                if loose_match:
                    text = text[: loose_match.start()]
    metadata_match = re.search(
        r"\s*\[(?=[^\]]*(?:\b(?:2160p|1080p|720p|480p|HEVC|x265|x264|H\.?264|"
        r"WEB(?:-DL|Rip)?|BluRay|BD|AAC|DDP|10bit|Hi10P|Dual-Audio|Multi-Subs)\b))"
        r"[^]]*\].*$",
        text,
        flags=re.IGNORECASE,
    )
    if metadata_match:
        text = text[: metadata_match.start()]
    text = re.sub(
        r"\s+\([^)]*(?:\b(?:BD|BluRay|WEBRip|WEB-DL|DVDRip|1080p|720p|480p)\b|"
        r"\b\d{3,4}x\d{3,4}\b)[^)]*\)?\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\s+(?:1080p|720p|480p|2160p|WEB|HEVC|x264|x265|DVDrip|HDTS|CAM|AAC|DDP).*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s+", " ", text).strip(" -–—[(")
    text = re.sub(r"[\s,]+$", "", text)
    return re.sub(r"\s+", " ", text).strip()


WATATEN_ALIASES = ("Watashi ni Tenshi ga Maiorita!", "Wataten! An Angel Flew Down to Me", "Wataten")
TENSEI_ELF_ALIASES = (
    "Tensei Elf",
    "The Reincarnated Elf Left on a Journey to Master His Magic and With His Extra Lifespan Became a Living Legend",
    "Majutsu wo Kiwamete Tabi ni Deta Tensei Elf, Moteamashita Jumyo de Ikeru Densetsu to Naru",
)
TENSEI_ELF_LABEL = ", ".join(TENSEI_ELF_ALIASES[:2])
TENSEI_ELF_KEYS = {norm(name) for name in (*TENSEI_ELF_ALIASES, TENSEI_ELF_LABEL)}


NARUMI_SHORTS = (
    "Kaijuu 8-gou - Narumi no Heijitsu", "Narumi's Week at Work",
    "Kaiju No 8 Original Short Anime Narumis Week at Work", "Kaiju No 8 Narumis Week at Work",
)
NARUMI_LABEL = ", ".join(NARUMI_SHORTS[:2])
NARUMI_KEYS = {norm(name) for name in (*NARUMI_SHORTS, NARUMI_LABEL)}


def known_anime_aliases(title: str) -> tuple[str, tuple[str, ...]]:
    lower = title.casefold()
    normalized = norm(title)
    if normalized in {"gakkatsu", "gakkatsu2ndseason"}:
        aliases = ("Gakkatsu!", "Gakkatsu! 2nd Season")
        return aliases[0], aliases
    if (
        normalized == "odebu"
        or "odebuakujoni" in normalized
        or "thefinalbossprinceissomehowobsessedwiththechubbyvillainessreincarnatedme" in normalized
    ):
        aliases = (
            "The Final-Boss Prince Is Somehow Obsessed with the Chubby Villainess Reincarnated Me",
            "Odebu Akujo ni Tensei Shitara",
        )
        return ", ".join(aliases), aliases
    if normalized in NARUMI_KEYS:
        return NARUMI_LABEL, NARUMI_SHORTS
    if normalized in TENSEI_ELF_KEYS:
        return TENSEI_ELF_LABEL, TENSEI_ELF_ALIASES
    if normalized in {"lockdownzonelevelx", "kankinkuikilevelx",
                      "lockdownzonelevelxkankinkuikilevelx", "kankinkuikilevelxlockdownzonelevelx"}:
        aliases = ("Lockdown Zone Level X", "Kankin Kuiki Level X")
        return ", ".join(aliases), aliases
    if normalized in {"watashinitenshigamaiorita", "wataten", "watatenanangelflewdowntome",
                      "watashinitenshigamaioritawatatenanangelflewdowntome"}:
        return ", ".join(WATATEN_ALIASES[:2]), WATATEN_ALIASES
    if "kanata kara" in lower or "from far away" in lower:
        aliases = ("From Far Away", "Kanata kara")
        return ", ".join(aliases), aliases
    if normalized in {
        "aotuworldreborn", "aotushijiereborn", "aotuworldrebornaotushijiereborn",
        "aotushijierebornaotuworldreborn",
    }:
        aliases = ("AOTU World Reborn", "AOTU Shijie Reborn")
        return ", ".join(aliases), aliases
    if normalized in {
        "uchinootoutodomogasumimasen", "pleaseexcusemyyoungerbrothers",
        "uchinootoutodomogasumimasenpleaseexcusemyyoungerbrothers",
        "pleaseexcusemyyoungerbrothersuchinootoutodomogasumimasen",
    }:
        aliases = ("Please Excuse My Younger Brothers", "Uchi no Otouto-domo ga Sumimasen")
        return ", ".join(aliases), aliases
    if normalized in {"dandivine", "juuoubushindandivine", "juuoumujindandivine",
                      "juuoubushindandivinedandivine", "juuoumujindandivinedandivine"}:
        aliases = ("Juuou Mujin Dandivine", "Dandivine", "Juuou Bushin Dandivine")
        return ", ".join(aliases[:2]), aliases
    if "zombiesagashitemasu" in normalized or "imlookingforazombie" in normalized:
        aliases = ("Zombie Sagashitemasu", "I'm Looking for a Zombie")
        return ", ".join(aliases), aliases
    if "darksummoner" in normalized or "imdatingadarksummoner" in normalized:
        aliases = ("Dark Summoner to Dekiteiru", "I'm Dating a Dark Summoner")
        return ", ".join(aliases), aliases
    if normalized in {
        "holmesofkyoto", "kyototeramachisanjounoholmes",
        "kyototeramachisanjonoholmes", "holmesofkyotokyototeramachisanjounoholmes",
        "kyototeramachisanjounoholmesholmesofkyoto",
    }:
        aliases = ("Holmes of Kyoto", "Kyoto Teramachi Sanjou no Holmes", "Kyoto Teramachi Sanjo no Holmes")
        return ", ".join(aliases[:2]), aliases
    if "paripi koumei" in lower or "ya boy kongming" in lower:
        aliases = ("Paripi Koumei", "Ya Boy Kongming!")
        return ", ".join(aliases), aliases
    if "yuusha ga shinda" in lower or "the legendary hero is dead" in lower:
        aliases = ("Yuusha ga Shinda!", "The Legendary Hero Is Dead!")
        return ", ".join(aliases), aliases
    if "yoku wakaru gendai mahou" in lower or "modern magic made simple" in lower:
        aliases = ("Yoku Wakaru Gendai Mahou", "Modern Magic Made Simple")
        return ", ".join(aliases), aliases
    if "kinsou no vermeil" in lower or "vermeil in gold" in lower:
        aliases = ("Kinsou no Vermeil", "Vermeil in Gold")
        return ", ".join(aliases), aliases
    if "beerus" in lower:
        aliases = ("Dragon Ball Super: Beerus", "Beerus")
        return aliases[0], aliases
    if "robotgirlszplus" in normalized or "robottogaruzuzettoplus" in normalized:
        aliases = ("Robot Girls Z Plus", "Robotto Garuzu Zetto Plus")
        return ", ".join(aliases), aliases
    if "thecoldsatosanisonlysweettome" in normalized or "shiotaiounosatousangaorenidakeamai" in normalized:
        aliases = (
            "Shiotaiou no Satou-san ga Ore ni dake Amai",
            "The Cold Sato-san is Only Sweet to Me",
        )
        return ", ".join(aliases), aliases
    if "meitanteiprecure" in normalized or "stardetectiveprecure" in normalized:
        aliases = ("Star Detective Precure", "Meitantei Precure!", "Meitantei Purikyua!")
        return ", ".join(aliases), aliases
    if "mygirlfriendsfriend" in normalized or "kanojonotomodachi" in normalized or "kanotomo" in normalized:
        aliases = ("My Girlfriend's Friend", "Kanojo no Tomodachi", "Kanotomo")
        return ", ".join(aliases), aliases
    known = (
        ("dan da dan", "Dan Da Dan, Dandadan"),
        (
            "ojisan wa kawaii mono ga osuki",
            "Ojisan wa Kawaii Mono ga Osuki, Uncle's Obsession with Cute Things",
        ),
        (
            "yowaki max",
            "Even Though I'm a Super Timid Noble Girl, I Accepted the Bet From My Cunning Fiance, "
            "Yowaki Max Reijou nanoni, Ratsuwan Konyakusha-sama no Kake ni Notte Shimatta",
        ),
        ("red river", "Red River, Sora wa Akai Kawa no Hotori"),
        (
            "sora wo kakeru shoujo",
            "The Girl Who Leapt Through Space, Sora wo Kakeru Shoujo",
        ),
        (
            "the girl who leapt through space",
            "The Girl Who Leapt Through Space, Sora wo Kakeru Shoujo",
        ),
        ("vlad love", "Vlad Love"),
        ("youjo senki", "The Saga of Tanya the Evil, Youjo Senki"),
        (
            "ranma (2024)",
            "Ranma ½ 2024, Ranma 1/2 2024, Ranma 1-2 2024",
        ),
        (
            "ace of diamond act ii",
            "Ace of the Diamond Act II Second Season, Diamond no Ace, Dia no Ace",
        ),
        (
            "meitantei precure",
            "Star Detective Precure, Meitantei Precure!, Meitantei Purikyua!",
        ),
        (
            "star detective precure",
            "Star Detective Precure, Meitantei Precure!, Meitantei Purikyua!",
        ),
        (
            "my girlfriends friend",
            "My Girlfriend's Friend, Kanojo no Tomodachi, Kanotomo",
        ),
        (
            "tensei kizoku",
            "Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World",
        ),
        (
            "kikansha no mahou",
            "Kikansha no Mahou wa Tokubetsu desu, A Returners Magic Should Be Special",
        ),
        (
            "chiramune",
            "Chiramune, Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle",
        ),
        (
            "dao of the bizarre immortal",
            "Dao of the Bizarre Immortal, Huo Wang, Dao Gui Yi Xian",
        ),
        (
            "huo wang",
            "Dao of the Bizarre Immortal, Huo Wang, Dao Gui Yi Xian",
        ),
        (
            "detective conan",
            "Detective Conan, Meitantei Conan, Case Closed",
        ),
        (
            "romelia senki",
            "Romelia War Chronicle, Romelia Senki",
        ),
        (
            "romelia war chronicle",
            "Romelia War Chronicle, Romelia Senki",
        ),
        (
            "tsuihou sareta tensei juukishi",
            "Tsuihou sareta Tensei Juukishi wa Game Chishiki de Musou suru, The Exiled Heavy Knight Knows How to Game the System",
        ),
        ("ramparts of ice", "Koori no Jouheki, The Ramparts of Ice"),
        ("beyond times gaze", "Beyond Times Gaze"),
        ("kamui hes behind you", "KAMUI, KAMUI Hes Behind You"),
        ("marikas love meter", "Marika's Love Meter Malfunction"),
        ("with vengeance sincerely your broken saintess", "With Vengeance, Sincerely, Your Broken Saintess"),
        ("ganso bang dream chan", "GANSO BanG Dream Chan"),
        (
            "tougen anki nikko kegon",
            "Tougen Anki Nikko Kegon no Taki-hen, Tougen Anki Nikko Kegon Falls Arc",
        ),
    )
    for needle, display in known:
        if needle in lower:
            return display, tuple(part.strip() for part in display.split(","))
    return title, (title,)


def expand_manual_rule_aliases(rule: Rule) -> Rule:
    """Expand a routing rule from the approved alias database, scoped by season."""
    try:
        rows = manual_alias_rows()
    except (OSError, ValueError, URLError) as exc:
        raise ValueError(f"ClickHouse-backed title alias lookup failed ({type(exc).__name__})") from exc

    def in_scope(row: dict[str, str]) -> bool:
        value = clean_text(row.get("season"))
        if not value:
            return True
        try:
            mapped_season = int(value)
        except ValueError:
            return False
        return mapped_season == 0 or rule.season is None or mapped_season == rule.season

    eligible = [
        row for row in rows
        if clean_text(row.get("active")).casefold() == "yes"
        and clean_text(row.get("mapping_type")) == "alias_append"
        and in_scope(row)
    ]
    seed_norms = {norm(alias) for alias in rule.aliases if norm(alias)}
    seeds = [row for row in eligible if norm(clean_text(row.get("alias"))) in seed_norms]
    canonical_norms = {norm(clean_text(row.get("canonical_title"))) for row in seeds}
    related = [
        row for row in eligible
        if norm(clean_text(row.get("canonical_title"))) in canonical_norms
    ]
    if not related:
        return rule

    canonical = clean_text(seeds[0].get("canonical_title"))
    aliases: list[str] = []
    for value in [*rule.aliases, *canonical.split(","), *(clean_text(row.get("alias")) for row in related)]:
        value = value.strip()
        if value and norm(value) not in {norm(item) for item in aliases}:
            aliases.append(value)
    display = canonical
    for alias in aliases:
        if norm(alias) not in norm(display):
            display += ", " + alias
    return replace(rule, display=display, aliases=tuple(aliases))


def manual_alias_rows() -> list[dict[str, str]]:
    global _MANUAL_ALIAS_ROWS
    if _MANUAL_ALIAS_ROWS is not None:
        return _MANUAL_ALIAS_ROWS
    api_url = os.environ.get("MEDIA_OPS_URL", "").strip().rstrip("/")
    if not api_url:
        _MANUAL_ALIAS_ROWS = []
        return _MANUAL_ALIAS_ROWS
    request = Request(api_url + "/api/media-ops/title-aliases", method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, ValueError) as exc:
        raise ValueError("ClickHouse-backed title alias lookup is unavailable") from exc
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, str):
        raise ValueError("ClickHouse-backed title alias response has no content")
    _MANUAL_ALIAS_ROWS = list(csv.DictReader(content.splitlines(), delimiter="\t"))
    return _MANUAL_ALIAS_ROWS


def torrent_member_paths(client: QbtClient, info: dict[str, Any], *, entries=None) -> list[tuple[dict[str, Any], Path]]:
    content = Path(str(info.get("content_path") or ""))
    save_path = Path(str(info.get("save_path") or ""))
    result: list[tuple[dict[str, Any], Path]] = []
    if entries is None:
        try:
            entries = client.files(str(info.get("hash") or ""))
        except QbtError:
            return []
    for entry in entries:
        if entry.get("priority", 1) <= 0:
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            continue
        candidates: list[Path] = []
        if content.is_absolute():
            if content.is_file() and content.name == relative.name:
                candidates.append(content)
            elif content.is_dir():
                candidates.append(content / relative)
                # qB lists the wrapper in member names even when content_path
                # already points inside that wrapper on the temporary disk.
                if relative.parts[0] == content.name:
                    candidates.append(content.parent / relative)
        if save_path.is_absolute():
            candidates.append(save_path / relative)
        for candidate in candidates:
            if (not candidate.is_symlink() and candidate.is_file()
                    and entry.get("size", 0) > 0
                    and candidate.stat().st_size == entry["size"]):
                result.append((entry, candidate))
                break
    return result


def torrent_video_paths(client: QbtClient, info: dict[str, Any]) -> list[Path]:
    return [path for entry, path in torrent_member_paths(client, info) if is_video(path)]


def qbt_batch_manifest(
    client: QbtClient, info: dict[str, Any], destination_dir: Path
) -> list[dict[str, Any]]:
    entries = client.files(str(info.get("hash") or ""))
    video_entries = sorted(
        (
            entry for entry in entries
            if entry.get("priority", 1) > 0
            and Path(str(entry.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
        ),
        key=lambda entry: str(entry.get("name") or "").casefold(),
    )
    resolved = {
        str(entry.get("name") or ""): (entry, path)
        for entry, path in torrent_member_paths(client, info, entries=entries)
        if is_video(path)
    }
    if not video_entries or len(resolved) != len(video_entries):
        raise ValueError("qB batch video members are not all resolved to exact local files")

    manifest: list[dict[str, Any]] = []
    for entry in video_entries:
        name = str(entry.get("name") or "")
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"unsafe qB batch member path: {name}")
        resolved_entry = resolved.get(name)
        if resolved_entry is None:
            raise ValueError(f"qB batch video member is missing locally: {name}")
        _, source = resolved_entry
        size = int(entry.get("size") or -1)
        if size <= 0 or source.stat().st_size != size:
            raise ValueError(f"qB batch member size mismatch: {source}")
        manifest.append({
            "name": name,
            "source": str(source),
            "destination": str(destination_dir / relative),
            "size": size,
        })
    return manifest


LADIES_SPECIALS = "Ladies versus Butlers! Specials [6Ew0]=unc"
LADIES_SPECIAL_FILES = frozenset(f"[DiabloTripleA] Ladies versus Butlers! - S00SP{i:02d}.mkv"
                                 for i in range(1, 7))


def reviewed_specials_wrapper(members: list[dict[str, Any]], target: Path) -> bool:
    if len(members) != 6 or target.name != LADIES_SPECIALS or target.exists() or target.is_symlink():
        return False
    inner = Path(members[0]["source"]).parent
    root = inner.parent
    if (inner.name != "Specials" or inner.is_symlink() or root.is_symlink()
            or not root.name.startswith("Ladies versus Butlers! [Season 1 + Specials + Extras] [Uncensored]")
            or set(root.iterdir()) != {inner}):
        return False
    expected = {inner / name for name in LADIES_SPECIAL_FILES}
    return (set(inner.iterdir()) == expected == {Path(m["source"]) for m in members}
            and all(not p.is_symlink() and p.is_file() for p in expected)
            and all(m["name"] == str(Path(m["source"]).relative_to(root.parent)) for m in members))


def batch_with_cover(client: QbtClient, info: dict[str, Any], videos: list[dict[str, Any]],
                     target: Path) -> list[dict[str, Any]]:
    """Include the selected cover in move receipts, never episode counts or decode jobs."""
    if not videos:
        return videos
    wrapper = Path(videos[0]["source"]).parent
    cover = wrapper / "folder.jpg"
    if wrapper.is_symlink() or cover.is_symlink() or not cover.is_file():
        return videos
    name = f"{wrapper.name}/folder.jpg"
    matches = [entry for entry in client.files(info["hash"]) if entry.get("name") == name]
    size = cover.stat().st_size
    if (len(matches) != 1 or matches[0].get("priority", 0) <= 0
            or matches[0].get("progress") != 1 or not size or matches[0].get("size") != size):
        return videos
    return [*videos, dict(name=name, source=str(cover), destination=str(target / name), size=size)]


def plain_batch_wrapper(members: list[dict[str, Any]], target: Path) -> bool:
    """One release folder, only selected regular members, into a new season."""
    if not members or target.exists() or target.is_symlink():
        return False
    sources = {Path(item["source"]) for item in members}
    wrapper = next(iter(sources)).parent
    if len({p.name.casefold() for p in sources}) != len(members) or wrapper.is_symlink():
        return False
    for item in members:
        path = Path(item["source"])
        if (path.parent != wrapper or path.is_symlink() or not path.is_file()
                or item["name"] != f"{wrapper.name}/{path.name}"):
            return False
    return set(wrapper.iterdir()) == sources


def reviewed_mixed_batch_wrapper(
    info: dict[str, Any], members: list[dict[str, Any]],
    rule: Rule, managed_paths: list[Path],
) -> tuple[dict[int, Path], list[Path]] | None:
    """Freeze a flat wrapper containing selected qB files and distinct local episodes."""
    if not members:
        return None
    sources = {Path(str(item["source"])) for item in members}
    wrapper = next(iter(sources)).parent
    if (wrapper.is_symlink() or not wrapper.is_dir()
            or any(path.parent != wrapper or path.is_symlink() for path in sources)):
        return None
    selected_episodes = {
        episode_key_for_rule(Path(str(item["name"])), rule) for item in members
    }
    if None in selected_episodes or len(selected_episodes) != len(members):
        return None
    torrent_hash = str(info.get("hash") or "").lower()
    if not re.fullmatch(r"[a-f0-9]{40}", torrent_hash):
        return None
    partfile_names = {f"{torrent_hash}.parts", f".{torrent_hash}.parts"}
    partfiles: list[Path] = []
    existing: dict[int, Path] = {}
    children = list(wrapper.iterdir())
    if any(child.is_symlink() or not child.is_file() for child in children):
        return None
    for child in children:
        if child in sources:
            continue
        if child.name in partfile_names:
            partfiles.append(child)
            continue
        if child.suffix.lower() not in VIDEO_EXTENSIONS or not merge_member_matches_rule(child, rule):
            return None
        episode = episode_key_for_rule(child, rule)
        if episode is None or episode in selected_episodes or episode in existing or child.stat().st_size <= 0:
            return None
        if any(path_under(managed, child) or path_under(child, managed) for managed in managed_paths):
            return None
        existing[episode] = child
    if len(partfiles) > 1:
        return None
    if set(children) != sources | set(existing.values()) | set(partfiles):
        return None
    return existing, partfiles


def qbt_video_entries(client: QbtClient, info: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        entry
        for entry in client.files(str(info.get("hash") or ""))
        if entry.get("priority", 1) > 0
        and Path(str(entry.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
    ]


def same_file(left: Path, right: Path) -> bool:
    try:
        return left.is_file() and right.is_file() and left.stat().st_size == right.stat().st_size and filecmp.cmp(
            left, right, shallow=False
        )
    except OSError:
        return False


def same_file_identity(left: Path, right: Path) -> bool:
    try:
        return left.is_file() and right.is_file() and os.path.samefile(left, right)
    except OSError:
        return False


def batch_episode_end(client: QbtClient, info: dict[str, Any], season: int) -> int | None:
    name = str(info.get("name") or "")
    match = re.search(r"\(\s*\d{1,3}\s*[-–—]\s*(\d{1,3})\s*\)", name)
    if match:
        return int(match.group(1))
    try:
        entries = client.files(str(info.get("hash") or ""))
    except QbtError:
        entries = []
    listed_episodes = {
        parsed[1]
        for entry in entries
        for parsed in [parse_season_episode(str(entry.get("name") or ""))]
        if parsed is not None and parsed[0] == season
    }
    if len(listed_episodes) > 1:
        return max(listed_episodes)
    videos = torrent_video_paths(client, info)
    episodes = {
        parsed[1]
        for path in videos
        for parsed in [parse_season_episode(path.name)]
        if parsed is not None and parsed[0] == season
    }
    return max(max(episodes), len(videos)) if len(videos) > 1 and episodes else None


def contextual_staging_rule(
    info: dict[str, Any], source: Path, name: str,
) -> Rule | None:
    """Infer a generic episode route only from an explicit library bucket and season context."""
    bucket = next(
        (parent for parent in source.parents if parent.name in {
            "_as", "_as-new", "_es", "_es2sort", "_ws", "_ws2sort", "_w2sort",
        }),
        None,
    )
    if bucket is None:
        return None

    parsed_name = parse_season_episode(name)
    parsed_source = parse_season_episode(source.name)
    parsed = parsed_name or parsed_source
    if parsed_name and parsed_source and parsed_name[0] != parsed_source[0]:
        return None

    season_parent = next(
        (
            parent for parent in source.parents
            if parent != bucket and re.search(r"\bS\s*0*\d{1,3}\b", parent.name, re.IGNORECASE)
        ),
        None,
    )
    season_match = re.search(
        r"\bS\s*0*(\d{1,3})\b",
        season_parent.name if season_parent else "",
        re.IGNORECASE,
    )
    season = parsed[0] if parsed else int(season_match.group(1)) if season_match else None
    if season is None:
        return None

    episode = parsed[1] if parsed else None
    if episode is None:
        for candidate in (name, source.name):
            loose = loose_episode(candidate)
            if loose:
                episode = loose[1]
                break
    if episode is None:
        numbered = re.fullmatch(
            r"(?:episode|episodes|ep|e)?[ ._-]*0*(\d{1,3})(?:v\d+)?",
            source.stem,
            re.IGNORECASE,
        )
        if numbered:
            episode = int(numbered.group(1))
    if episode is None:
        return None

    display = display_title(name)
    if not display or not re.search(r"[a-z]", norm(display)):
        display = display_title(season_parent.name if season_parent else "")
    if not display:
        return None
    display, aliases = known_anime_aliases(display)
    year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", name)
    year = int(year_match.group(0)) if year_match else None
    total, _, _ = folder_marker_metadata(season_parent.name) if season_parent else (None, "w0", "")

    if bucket.name in {"_as", "_as-new"}:
        root = ANIME_FINAL if bucket.name == "_as" else ANIME_STAGING
        return Rule("contextual_anime_episode", "anime_episode", root, display, aliases, season, episode, year=year, total=total)
    if bucket.name in {"_es", "_es2sort"}:
        root = EASTERN_FINAL if bucket.name == "_es" else EASTERN_STAGING
        return Rule("contextual_eastern_episode", "live_action_episode", root, display, aliases, season, episode, year=year, total=total)
    if bucket.name == "_ws":
        return Rule("contextual_western_episode", "live_action_episode", WESTERN_FINAL, display, aliases, season, episode, year=year, total=total)
    return Rule("contextual_western_episode", "live_action_episode", ws_root_for(source), display, aliases, season, episode, year=year, total=total)


def library_context_roots(source: Path) -> tuple[tuple[Path, str], ...]:
    roots = [
        (ANIME_FINAL, "anime"),
        (ANIME_STAGING, "anime"),
        (EASTERN_FINAL, "eastern"),
        (EASTERN_STAGING, "eastern"),
        (WESTERN_FINAL, "western"),
        (WESTERN_FINAL.parent / "_ws2sort", "western"),
        (WESTERN_FINAL.parent / "_w2sort", "western"),
    ]
    for parent in source.parents:
        if parent.name.casefold() == "downloads":
            roots.extend(
                (parent / name, "western")
                for name in ("_ws2sort", "_w2sort")
            )
    return tuple(dict.fromkeys(roots))


@lru_cache(maxsize=16)
def fallback_title_candidates(root: Path, stamp: int):
    """Share a stale root's names across titles without probing every SSHFS child."""
    return tuple(
        (child, frozenset(title_keys(display_title(child.name))))
        for child in root.iterdir()
    )


@lru_cache(maxsize=16)
def existing_season_folders(
    roots: tuple[tuple[str, str, int], ...],
    query_keys: frozenset[str] | None = None,
) -> tuple[tuple[str, str, int, str, str, int | None], ...]:
    """Only the parent's display title contributes keys, including for nested seasons."""
    result: list[tuple[str, str, int, str, str, int | None]] = []

    def season_number(name: str) -> int | None:
        match = re.search(r"\b(?:S\s*0*|season\s*0*)(\d{1,3})\b", name, re.IGNORECASE)
        return int(match.group(1)) if match else None

    for root_value, family, stamp in roots:
        root = Path(root_value)
        if _LIBRARY_INDEX is not None and indexed_path_is_fresh(root):
            children = [
                Path(str(row["path"])) for row in indexed_children(root)
                if int(row.get("is_dir") or 0) == 1 and not Path(str(row["path"])).name.startswith(".")
            ]
        else:
            try:
                if query_keys is None:
                    children = list(root.iterdir())
                else:
                    children = [child for child, keys in fallback_title_candidates(root, stamp)
                                if not keys.isdisjoint(query_keys)]
            except OSError:
                continue
        for child in children:
            if _LIBRARY_INDEX is not None and indexed_path_is_fresh(root):
                child_row = indexed_entry(child)
                if child_row is None or int(child_row.get("is_dir") or 0) != 1:
                    continue
                if query_keys is not None and query_keys.isdisjoint(title_keys(display_title(child.name))):
                    continue
            if not child.is_dir():
                continue
            child_season = season_number(child.name)
            if child_season is not None:
                title = display_title(child.name)
                if title:
                    total, _, _ = folder_marker_metadata(child.name)
                    result.append((family, root_value, child_season, title, str(child), total))
                continue
            if _LIBRARY_INDEX is not None and indexed_path_is_fresh(child):
                nested = [
                    Path(str(row["path"])) for row in indexed_children(child)
                    if int(row.get("is_dir") or 0) == 1
                ]
            else:
                try:
                    nested = list(child.iterdir())
                except OSError:
                    continue
            for season_dir in nested:
                if _LIBRARY_INDEX is not None and indexed_path_is_fresh(child):
                    season_row = indexed_entry(season_dir)
                    if season_row is None or int(season_row.get("is_dir") or 0) != 1:
                        continue
                if not season_dir.is_dir():
                    continue
                season = season_number(season_dir.name)
                if season is None:
                    continue
                title = display_title(child.name)
                if title:
                    total, _, _ = folder_marker_metadata(season_dir.name)
                    result.append((family, root_value, season, title, str(season_dir), total))
    return tuple(result)


# The index drops accented characters while scene names transliterate them.
# Keep this pair scoped to the spin-off, not the entire franchise.
OTHER_WAY_TITLES = ("90 Day Fiancé: The Other Way", "90 Day Fiance The Other Way")
OTHER_WAY_KEYS = frozenset(map(norm, OTHER_WAY_TITLES))
HUSBAND_2026_TITLES = ("The Husband 2026", "Gyeolhonui Wanseong")
HUSBAND_2026_KEYS = frozenset(map(norm, HUSBAND_2026_TITLES))
HIGH_KOREA_TITLES = ("High Korea Under the Influence", "High Korea Yakhan Saramdeul")
HIGH_KOREA_KEYS = frozenset(map(norm, HIGH_KOREA_TITLES))
# Keep Hangul for exact matching; norm() would collapse unrelated titles to "highkorea".
HIGH_KOREA_UNICODE_KEYS = HIGH_KOREA_KEYS | {"highkorea약한사람들"}
KOREAN_DRAMAS_2026 = (
    # https://www.netflix.com/title/82007623
    (("Boyfriend on Demand", "Wolgannamchin"), 10),
    # https://www.tvmaze.com/shows/90685/we-are-all-trying-here
    (("We Are All Trying Here", "Moduga Jashinui Mugachihamgwa Ssawoogoidda"), 12),
)
KOREAN_DRAMA_BY_TITLE = {norm(title): (names, total)
                         for names, total in KOREAN_DRAMAS_2026 for title in names}


def high_korea_title(value: str) -> bool:
    return re.sub(r"[\W_]+", "", value.casefold()) in HIGH_KOREA_UNICODE_KEYS


def title_keys(value: str) -> set[str]:
    display, aliases = known_anime_aliases(value)
    keys = {
        key
        for item in (value, display, *aliases)
        for part in item.split(",")
        if len(key := norm(part.strip())) >= 5
    }
    if keys & OTHER_WAY_KEYS:
        keys.update(OTHER_WAY_KEYS)
    if keys & HUSBAND_2026_KEYS:
        keys.update(HUSBAND_2026_KEYS)
    if keys & HIGH_KOREA_KEYS or ("약한" in value and high_korea_title(value)):
        keys.update(HIGH_KOREA_KEYS)
    for key in keys.intersection(KOREAN_DRAMA_BY_TITLE):
        keys.update(map(norm, KOREAN_DRAMA_BY_TITLE[key][0]))
    return keys


def library_title_hints(
    infos: Iterable[dict[str, Any]], sources_by_hash: dict[str, Path | None] | None = None,
) -> list[str]:
    """Build normalized ClickHouse lookup keys from qB titles and known aliases."""
    hints: set[str] = set()
    sources_by_hash = sources_by_hash or {}
    for info in infos:
        name = str(info.get("name") or "")
        values = [display_title(name)]
        source = sources_by_hash.get(str(info.get("hash") or "").lower())
        content_path = Path(str(info.get("content_path") or ""))
        if source is not None:
            values.append(display_title(source.stem))
        elif content_path.suffix.lower() in VIDEO_EXTENSIONS:
            values.append(display_title(content_path.stem))
        normalized_name = norm(name)
        for needle, year, _category, display, aliases in KNOWN_COMPLETED_FILM_ROUTES:
            if needle in normalized_name and re.search(rf"(?<!\d){year}(?!\d)", name):
                values.extend((display, *aliases))
        for value in values:
            hints.update(title_keys(value))
            # The title API drops keys shorter than five characters. In mixed
            # batches that silently omitted canonical folders such as Kiff S02.
            short = norm(value)
            if 2 <= len(short) < 5:
                parsed = parse_season_episode(name) or parse_season_episode(content_path.name)
                if parsed:
                    hints.add(f"{short}s{parsed[0]:02d}")
    return sorted(hints)


def existing_library_episode_rule(
    info: dict[str, Any], source: Path, name: str,
) -> Rule | None:
    parsed = parse_season_episode(name) or parse_season_episode(source.name)
    loose = loose_episode(name) or loose_episode(source.name)
    episode = parsed[1] if parsed else loose[1] if loose else None
    if episode is None:
        return None

    query_title = display_title(name) or display_title(source.name)
    query_keys = title_keys(query_title)
    if not query_keys:
        return None

    roots = library_context_roots(source)
    root_signature: list[tuple[str, str, int]] = []
    for root, family in roots:
        try:
            stamp = root.stat().st_mtime_ns if root.is_dir() else 0
        except OSError:
            stamp = 0
        root_signature.append((str(root), family, stamp))
    records = existing_season_folders(tuple(root_signature), frozenset(query_keys))

    matched = [record for record in records if query_keys & title_keys(record[3])]
    if not matched:
        return None
    used_episode_continuation = False
    if parsed is not None:
        season = parsed[0]
        matched = [record for record in matched if record[2] == season]
        if not matched:
            return None
    else:
        source_parent = source if source.is_dir() else source.parent
        source_matches = [record for record in matched if Path(record[4]) == source_parent]
        source_seasons = {record[2] for record in source_matches}
        if len(source_seasons) == 1:
            season = next(iter(source_seasons))
            matched = [record for record in matched if record[2] == season]
        else:
            seasons = {record[2] for record in matched}
            if len(seasons) == 1:
                season = next(iter(seasons))
            else:
                continuations = [
                    record for record in matched
                    if episode - 1 in parse_marker(Path(record[4]).name)
                ]
                continuation_seasons = {record[2] for record in continuations}
                if len(continuation_seasons) != 1:
                    return None
                season = next(iter(continuation_seasons))
                matched = [record for record in continuations if record[2] == season]
                used_episode_continuation = True

    families = {record[0] for record in matched}
    if len(families) != 1:
        return None
    family = next(iter(families))
    final_root = {
        "anime": ANIME_FINAL,
        "eastern": EASTERN_FINAL,
        "western": WESTERN_FINAL,
    }[family]
    final_matches = [record for record in matched if Path(record[1]) == final_root]
    matching_roots = {Path(record[1]) for record in matched}
    if final_matches:
        selected = final_matches
        destination_root = final_root
    elif len(matching_roots) == 1:
        destination_root = next(iter(matching_roots))
        selected = matched
    else:
        canonical_staging_root = WESTERN_FINAL.parent / "_ws2sort"
        if canonical_staging_root in matching_roots:
            destination_root = canonical_staging_root
            selected = [record for record in matched if Path(record[1]) == destination_root]
        else:
            source_root = next(
                (parent for parent in (source, *source.parents) if parent.name in {"_ws2sort", "_w2sort"}),
                None,
            )
            if source_root not in matching_roots:
                return None
            destination_root = source_root
            selected = [record for record in matched if Path(record[1]) == destination_root]

    canonical, known_aliases = known_anime_aliases(query_title)
    if norm(canonical) == norm(query_title):
        canonical = max((record[3] for record in selected), key=len)
    aliases = tuple(dict.fromkeys(
        part.strip()
        for value in (canonical, *known_aliases, query_title, *(record[3] for record in selected))
        for part in value.split(",")
        if len(norm(part.strip())) >= 5
    ))
    kind = "anime_episode" if family == "anime" else "live_action_episode"
    year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", name)
    year = int(year_match.group(0)) if year_match else None
    totals = {record[5] for record in selected if record[5] is not None}
    total = next(iter(totals)) if len(totals) == 1 else None
    if total is None:
        total = global_anime_season_total(query_title, season)
    return Rule(
        "existing_library_episode_continuation" if used_episode_continuation else "existing_library_title_season",
        kind,
        destination_root,
        canonical,
        aliases,
        season,
        episode,
        year=year,
        total=total,
    )


def known_completed_film_rule(name: str, source: Path) -> Rule | None:
    if parse_season_episode(name) is not None or parse_season_episode(source.name) is not None:
        return None
    normalized_name = norm(name)
    for needle, year, category, display, aliases in KNOWN_COMPLETED_FILM_ROUTES:
        if needle not in normalized_name or not re.search(rf"(?<!\d){year}(?!\d)", name):
            continue
        if category == "anime":
            matches = matching_dirs(ANIME_FINAL, aliases, None)
            exact_matches = []
            if source.is_file():
                source_size = source.stat().st_size
                for folder in matches:
                    if any(
                        candidate.name.casefold() == source.name.casefold()
                        and candidate.stat().st_size == source_size
                        and same_file(source, candidate)
                        for candidate in iter_videos(folder)
                    ):
                        exact_matches.append(folder)
            if exact_matches:
                return Rule(
                    f"known_anime_film_{needle}",
                    "anime_movie_existing",
                    exact_matches[0],
                    f"{display} {year}",
                    aliases,
                    year=year,
                )
            if len(matches) == 1:
                return Rule(
                    f"known_anime_film_{needle}",
                    "anime_movie_existing",
                    matches[0],
                    f"{display} {year}",
                    aliases,
                    year=year,
                )
            if len(matches) > 1:
                canonical = norm(f"{display} {year}")
                canonical_matches = [
                    folder for folder in matches
                    if norm(folder_base(folder.name)) == canonical
                ]
                if len(canonical_matches) == 1:
                    return Rule(
                        f"known_anime_film_{needle}",
                        "anime_movie_existing",
                        canonical_matches[0],
                        f"{display} {year}",
                        aliases,
                        year=year,
                    )
                raise ValueError(
                    f"multiple existing folders for {display} {year}: "
                    f"{', '.join(str(path) for path in matches)}"
                )
            return Rule(
                f"known_anime_film_{needle}",
                "anime_movie",
                ANIME_FINAL,
                f"{display} {year}",
                aliases,
                year=year,
            )

        if category == "eastern":
            return Rule(
                f"known_eastern_film_{needle}",
                "eastern_movie",
                EASTERN_MOVIE_ROOT,
                display,
                aliases,
                year=year,
            )

        year_root = WESTERN_MOVIE_ROOT / (
            "_wSequels" if category == "western_sequels" else f"_w{year}"
        )
        matches = known_movie_dirs(year_root, aliases, year)
        exact_matches = []
        if source.is_file():
            source_size = source.stat().st_size
            for folder in matches:
                if any(
                    candidate.name.casefold() == source.name.casefold()
                    and candidate.stat().st_size == source_size
                    and same_file(source, candidate)
                    for candidate in iter_videos(folder)
                ):
                    exact_matches.append(folder)
        if exact_matches:
            destination_dir = exact_matches[0]
        elif len(matches) == 1:
            destination_dir = matches[0]
        elif len(matches) > 1:
            canonical = norm(f"{display} {year}")
            canonical_matches = [
                folder for folder in matches
                if norm(folder_base(folder.name)) == canonical
            ]
            if len(canonical_matches) != 1:
                raise ValueError(
                    f"multiple existing folders for {display} {year}: "
                    f"{', '.join(str(path) for path in matches)}"
                )
            destination_dir = canonical_matches[0]
        else:
            destination_dir = year_root / f"{display} {year} [w0]"
        return Rule(
            f"known_western_film_{needle}",
            "western_movie_existing",
            destination_dir,
            f"{display} {year}",
            aliases,
            year=year,
        )
    return None


def known_movie_dirs(root: Path, aliases: tuple[str, ...], year: int) -> list[Path]:
    matches = set(matching_dirs(root, aliases, None))
    if root.is_dir():
        try:
            children = [
                path for path in root.iterdir()
                if path.is_dir() and not path.name.startswith(".")
            ]
        except OSError:
            children = []
        alias_keys = tuple(norm(alias) for alias in aliases if norm(alias))
        year_re = re.compile(rf"(?<!\d){year}(?!\d)")
        for child in children:
            base = folder_base(child.name)
            normalized_base = norm(base)
            if year_re.search(base) and any(alias in normalized_base for alias in alias_keys):
                matches.add(child)
    return sorted(matches, key=lambda path: str(path).casefold())


def rule_for(client: QbtClient, info: dict[str, Any], source: Path) -> Rule | None:
    if is_hnime_scope(info, source):
        return None
    name = str(info.get("name") or source.name)
    lower = name.lower()
    parsed = parse_season_episode(name)

    if (client is not None
            and name == "[project-gxs] Hyakko [10bit 720p]"
            and source.parent.name == "[project-gxs] Hyakko [10bit 720p]"):
        episodes: set[int] = set()
        extras = 0
        for entry in qbt_video_entries(client, info):
            relative = Path(str(entry.get("name") or ""))
            if relative.parent != Path("[project-gxs] Hyakko [10bit 720p]"):
                return None
            member = relative.name
            match = re.fullmatch(
                r"\[project-gxs\] Hyakko - 0*(\d{1,2}) \[10bit 720p\] \[[0-9A-F]{8}\]\.mkv",
                member,
                flags=re.IGNORECASE,
            )
            if match:
                episode = int(match.group(1))
                if not 1 <= episode <= 13 or episode in episodes:
                    return None
                episodes.add(episode)
            elif member == "[project-gxs] Hyakko - OVA [10bit DVD 480p] [6C5A8CAF].mkv":
                extras += 1
            else:
                return None
        if episodes != set(range(1, 14)) or extras != 1:
            return None
        return Rule(
            "hyakko_s01", "anime_batch", ANIME_FINAL, "Hyakko", ("Hyakko",),
            season=1, total=13, episodes=tuple(sorted(episodes)),
        )

    if lower == "ko seiki beast sanjuushi (ko century beast warriors) (k.o. beast)":
        if client is None or source.parent != ANIME_STAGING / "KO Seiki Beast Sanjuushi":
            return None
        # The combined OVA release uses continuous numbering from 01 to 07.
        episodes = []
        for member in qbt_video_entries(client, info):
            match = re.fullmatch(r"KO Seiki Beast Sanjuushi/KO_Century_Beast_0([1-7])(?:\[[^/\]]+\])+\.mkv",
                                 member["name"])
            if not match:
                return None
            episodes.append(int(match[1]))
        if sorted(episodes) != list(range(1, 8)):
            return None
        aliases = ("K.O. Beast", "KO Seiki Beast Sanjuushi", "KO Century Beast Warriors", "KO Century Beast")
        return Rule("ko_beast_ova", "anime_batch", ANIME_STAGING, ", ".join(aliases[:3]) + " OVA",
                    aliases, 1, 7, year=1992, total=7, episodes=tuple(sorted(episodes)))

    if client is not None and norm(name) == norm("Future GPX Cyber Formula [480p DVD] unofficial batch"):
        wrapper = "Future GPX Cyber Formula TV [480p,12.2GB] (1991)"
        entries = qbt_video_entries(client, info)
        episodes = []
        for entry in entries:
            relative = Path(str(entry.get("name") or ""))
            match = re.fullmatch(
                r"\[Exiled-Destiny\] Future GPX Cyber Formula Ep(\d{2}) "
                r"(?:\([A-F0-9]{8}\)|\[[A-F0-9]{8}\])\.mkv",
                relative.name,
                flags=re.IGNORECASE,
            )
            if relative.parent != Path(wrapper) or match is None:
                return None
            episodes.append(int(match.group(1)))
        if (source.parent.name != wrapper or len(entries) != 37
                or sorted(episodes) != list(range(1, 38))):
            return None
        aliases = ("Future GPX Cyber Formula", "Shinseiki GPX Cyber Formula")
        return Rule(
            "future_gpx_cyber_formula_s01", "anime_batch", ANIME_FINAL,
            ", ".join(aliases), aliases, 1, 37,
            year=1991, total=37, episodes=tuple(episodes),
        )

    if parsed and lower.startswith("miraculous"):
        title = "Miraculous Tales of Ladybug and Cat Noir"
        aliases = (title, "Miraculous Tales of Ladybug Cat Noir")
        prefix = "(?:" + "|".join(r"[ ._-]+".join(alias.split()) for alias in aliases) + r")[ ._-]+"
        if re.match(prefix + r"S\d+E", name, re.I):
            episode = rf"S{parsed[0]:02}E{parsed[1]:02}(?![\dE]|-\d)"
            if not all(re.match(prefix + episode, value, re.I) for value in (name, source.name)):
                return None
            return Rule("miraculous", "anime_episode", ANIME_STAGING, title, aliases, *parsed)

    # Western release labels do not make this Adult Swim cartoon live action.
    if (parsed and parsed[0] == 1 and 1 <= parsed[1] <= PRESIDENT_CURTIS_S01_TOTAL
            and parsed == parse_season_episode(source.name)
            and all(re.match(r"^President[ ._-]+Curtis[ ._-]+S01E\d{2}(?![\dE]|-\d)", value, re.I)
                    for value in (name, source.name))):
        return Rule("president_curtis_s01", "anime_episode", ANIME_STAGING,
                    "President Curtis", ("President Curtis",), 1, parsed[1],
                    year=2026, total=PRESIDENT_CURTIS_S01_TOTAL)

    # The Judas continuation is labelled Special only in the torrent title.
    if (re.fullmatch(r"\[Judas\] Wonder Egg Priority - S01E13 \(Special\)(?: \[.*\])?", name, re.I)
            and source.stem.casefold() == "[judas] wonder egg priority - s01e13"):
        return Rule("wonder_egg_special", "anime_movie", ANIME_FINAL,
                    "Wonder Egg Priority Special 2021", ("Wonder Egg Priority Special",), year=2021)

    known_film = known_completed_film_rule(name, source)
    if known_film is not None:
        return known_film

    if client is not None and norm(name) == norm(
        "[Tanoshi] Robot Girls Z 01-09 [BD 1080p Hi10P FLAC]"
    ):
        details = robot_girls_z_grouped_route_details(client, info, source)
        if details["eligible"]:
            return Rule(
                "robot_girls_z_s01_grouped_batch",
                "anime_batch",
                ANIME_FINAL,
                "Robot Girls Z, Robotto Garuzu Zetto",
                ("Robot Girls Z", "Robotto Garuzu Zetto"),
                1,
                9,
                year=2014,
                total=9,
            )

    if client is not None and "robotgirlszspecials" in norm(name):
        entries = qbt_video_entries(client, info)
        specials = [
            match.group(1)
            for entry in entries
            if (match := re.search(
                r"(?:^|[_ -])(\d{1,2}\.\d)(?=[_ .(\[]|$)",
                Path(str(entry.get("name") or "")).name,
                flags=re.IGNORECASE,
            ))
        ]
        if len(entries) == 3 and sorted(specials) == ["3.5", "6.5", "9.5"]:
            aliases = ("Robot Girls Z Specials", "Robotto Garuzu Zetto Specials")
            return Rule(
                "robot_girls_z_specials",
                "anime_batch",
                ANIME_FINAL,
                ", ".join(aliases),
                aliases,
                1,
                3,
                year=2014,
                total=3,
            )

    if (
        client is not None
        and "zoku sayonara zetsubou sensei" in lower
        and re.search(r"\bs0?2\b", lower)
    ):
        try:
            entries = [
                entry for entry in client.files(str(info.get("hash") or ""))
                if entry.get("priority", 1) > 0
                and Path(str(entry.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
            ]
        except QbtError:
            entries = []
        episodes = {
            int(match.group(1))
            for entry in entries
            if (match := re.search(
                r"\s[-–—]\s*e0*(\d{1,3})(?!\d)",
                str(entry.get("name") or ""),
                flags=re.IGNORECASE,
            ))
        }
        if len(entries) == 13 and episodes == set(range(1, 14)):
            aliases = (
                "Sayonara, Zetsubou-Sensei",
                "Zoku Sayonara Zetsubou Sensei",
            )
            return Rule(
                "zoku_sayonara_zetsubou_sensei_s02",
                "anime_batch",
                ANIME_FINAL,
                ", ".join(aliases),
                aliases,
                2,
                13,
                year=2008,
                total=13,
            )

    if client is not None and "zansayonarazetsubousensei" in norm(name):
        entries = qbt_video_entries(client, info)
        episodes = {
            int(match.group(1))
            for entry in entries
            if (match := re.search(
                r"(?:\s[-–—]\s*|[-_]_?)0*(\d{1,2})(?:v\d+)?(?=[\s._\[]|$)",
                Path(str(entry.get("name") or "")).name,
                flags=re.IGNORECASE,
            ))
        }
        if len(entries) == 13 and episodes == set(range(1, 14)):
            aliases = ("Sayonara Zetsubou Sensei", "Zan Sayonara Zetsubou Sensei")
            return Rule(
                "zan_sayonara_zetsubou_sensei_s03",
                "anime_batch",
                ANIME_FINAL,
                ", ".join(aliases),
                aliases,
                3,
                13,
                year=2009,
                total=13,
            )

    if client is not None and (
        "sorawokakerushoujo" in norm(name) or "thegirlwholeaptthroughspace" in norm(name)
    ):
        entries = qbt_video_entries(client, info)
        episodes = {
            int(match.group(1))
            for entry in entries
            if (match := re.search(
                r"sora[_ .-]+wo[_ .-]+kakeru[_ .-]+shoujo[_ .-]+0*(\d{1,2})_",
                str(entry.get("name") or ""),
                flags=re.IGNORECASE,
            ))
        }
        if len(entries) == 30 and episodes == set(range(1, 27)):
            aliases = ("The Girl Who Leapt Through Space", "Sora wo Kakeru Shoujo")
            return Rule(
                "the_girl_who_leapt_through_space_s01",
                "anime_batch",
                ANIME_FINAL,
                ", ".join(aliases),
                aliases,
                1,
                26,
                year=2009,
                total=26,
            )

    series_episode = parsed or parse_season_episode(source.name)
    if series_episode is not None:
        season, episode = series_episode
        title_context = f"{name} {source.parent.name}"
        total = known_western_season_total(title_context, season)
        if total is not None:
            year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", title_context)
            return Rule(
                "superman_and_lois",
                "live_action_episode",
                ws_root_for(source),
                "Superman & Lois",
                ("Superman & Lois", "Superman and Lois"),
                season,
                episode,
                year=int(year_match.group(0)) if year_match else None,
                total=total,
            )

    if re.search(r"\bdora[ ._-]+2024\b", lower) and parsed is not None:
        return Rule(
            "dora_2024",
            "anime_episode",
            ANIME_STAGING,
            "Dora",
            ("Dora", "Dora 2024"),
            parsed[0],
            parsed[1],
            year=2024,
        )

    if (
        parsed is not None
        and group_of(name) == "Judas"
        and norm(display_title(name)) == norm("Tensei shita")
    ):
        aliases = (
            "That Time I Got Reincarnated as a Slime",
            "Tensei Shitara Slime Datta Ken",
        )
        return Rule(
            "judas_tensei_shita_slime",
            "anime_episode",
            ANIME_STAGING,
            ", ".join(aliases),
            aliases,
            parsed[0],
            parsed[1],
            total=24,
        )

    ace_s04 = re.match(
        r"(?i)^(?:\[[^]]+\]\s*)?(?:Ace[ ._-]+of[ ._-]+the[ ._-]+Diamond|Dia[ ._-]+no[ ._-]+Ace)[ ._-]+S0*4E\d+",
        name,
    )
    if "ace of diamond act ii s2" in lower or ace_s04:
        episode = parsed[1] if parsed and parsed[0] == (4 if ace_s04 else 2) else None
        if episode is None:
            episode = parse_episode(name, 2) or parse_episode(source.name, 2)
        # Act II season two is library S04. Never fall back to the older S02.
        finale = 25  # https://diaace.com/arrivals/8318/
        if episode is not None and 1 <= episode <= finale:
            aliases = (
                "Ace of the Diamond Act II Second Season",
                "Diamond no Ace",
                "Dia no Ace",
            )
            return Rule(
                "ace_of_diamond_act_ii_s02",
                "anime_episode",
                ANIME_STAGING,
                ", ".join(aliases),
                aliases,
                4,
                episode,
                year=2026,
                total=finale,
            )
        return None

    normalized_name = norm(name)
    if "ranma" in normalized_name and "2024" in normalized_name and parsed is not None:
        season_year = {1: 2024, 2: 2025, 3: 2026}.get(parsed[0])
        aliases = (
            "Ranma ½ 2024",
            "Ranma 1/2 2024",
            "Ranma 1-2 2024",
        )
        return Rule(
            "ranma_2024_s03" if parsed[0] == 3 else "ranma_2024",
            "anime_episode",
            ANIME_STAGING,
            ", ".join(aliases),
            aliases,
            parsed[0],
            parsed[1],
            year=season_year,
            total=12,
        )

    if "meitanteiprecure" in normalized_name or "stardetectiveprecure" in normalized_name:
        loose = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
        if loose is not None:
            aliases = (
                "Star Detective Precure",
                "Meitantei Precure!",
                "Meitantei Purikyua!",
            )
            return Rule(
                "star_detective_precure_s01",
                "anime_episode",
                ANIME_STAGING,
                ", ".join(aliases),
                aliases,
                1,
                loose[1],
                year=2026,
            )

    if (
        "mygirlfriendsfriend" in normalized_name
        or "kanojonotomodachi" in normalized_name
        or "kanotomo" in normalized_name
    ):
        loose = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
        if loose is not None:
            aliases = (
                "My Girlfriend's Friend",
                "Kanojo no Tomodachi",
                "Kanotomo",
            )
            return Rule(
                "my_girlfriends_friend_s01",
                "anime_episode",
                ANIME_STAGING,
                ", ".join(aliases),
                aliases,
                1,
                loose[1],
                year=2026,
                total=12,
            )

    if "vertex force" in lower:
        loose = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
        if loose is not None:
            aliases = ("VERTEX FORCE", "Bātekkusu Fōsu")
            return Rule(
                "vertex_force_s01",
                "anime_episode",
                ANIME_STAGING,
                ", ".join(aliases),
                aliases,
                1,
                loose[1],
                year=2026,
                total=12,
            )

    if "robotgirlszplus" in norm(name) or "robotgirlszplus" in norm(source.name):
        display, aliases = known_anime_aliases(display_title(name) or display_title(source.name))
        episode_info = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
        season = episode_info[0] if episode_info else 1
        batch_end = batch_episode_end(client, info, season) if client is not None else None
        if batch_end is not None and batch_end > 1:
            return Rule(
                "robot_girls_z_plus_s01",
                "anime_batch",
                ANIME_STAGING,
                display,
                aliases,
                season,
                batch_end,
                year=2015,
                total=6,
            )
        if episode_info is not None and 1 <= episode_info[1] <= 6:
            return Rule(
                "robot_girls_z_plus_s01",
                "anime_episode",
                ANIME_STAGING,
                display,
                aliases,
                season,
                episode_info[1],
                year=2015,
                total=6,
            )

    if parsed and parsed[0] == 2 and re.match(
        r"^(?:\[[^\]]+\]\s*)?Black[ ._-]+Clover[ ._-]+S0*2E\d+", name, re.I
    ):
        display, aliases = known_anime_aliases("Black Clover")
        return Rule("black_clover_s02", "anime_episode", ANIME_STAGING,
                    display, aliases, 2, parsed[1], total=13)

    mapped_global = global_anime_episode(name) or global_anime_episode(source.name)
    if mapped_global is not None and (
        parsed is None
        or (parsed[0] > 1 and mapped_global[2] == parsed[0] and mapped_global[4]
            and parsed[1] > mapped_global[4])
        or (
            parsed[0] == 1
            and (mapped_global[2] != 1 or mapped_global[3] == parsed[1])
        )
    ):
        display, aliases, season, episode, total = mapped_global
        year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", name)
        year = int(year_match.group(0)) if year_match else None
        key = (
            "kanata_kara_s01"
            if "Kanata kara" in aliases
            else "yowaki_max_s01"
            if "Yowaki Max Reijou nanoni" in aliases
            else "verified_global_anime_episode"
        )
        return Rule(
            key,
            "anime_episode",
            ANIME_STAGING,
            display,
            aliases,
            season,
            episode,
            year=year,
            total=total,
        )

    if parsed is not None and parsed[0] == 1 and mapped_global is None:
        for candidate in (name, source.name):
            normalized = norm(candidate)
            for needle, display, ranges, _ in GLOBAL_ANIME_EPISODE_NUMBERING:
                canonical, aliases = known_anime_aliases(display)
                title_keys = {norm(needle), norm(canonical), *(norm(alias) for alias in aliases)}
                if not any(key and key in normalized for key in title_keys):
                    continue
                first_season_end = max(
                    (last for _, last, season, _ in ranges if season == 1),
                    default=ranges[0][0] - 1,
                )
                if parsed[1] > first_season_end:
                    return None

    if "basquash" in lower:
        compact = loose_episode(name.replace("_", " "))
        episode = parsed[1] if parsed and parsed[0] == 1 else (compact[1] if compact else None)
        if episode is not None:
            title = "Basquash!, Basukasshu"
            return Rule(
                "basquash_s01",
                "anime_episode",
                ANIME_FINAL,
                title,
                ("Basquash!", "Basukasshu"),
                1,
                episode,
                year=2009,
                total=26,
            )

    if "lets make a deal" in lower and re.search(r"\b2026[ ._-]+12[ ._-]+15\b", lower):
        return Rule(
            "lets_make_a_deal",
            "live_action_episode",
            ws_root_for(source),
            "Let's Make a Deal",
            ("Let's Make a Deal", "Lets Make a Deal"),
            18,
            60,
            year=2026,
        )

    if (
        norm(display_title(name)) == norm("It's Okay to Not Be Okay")
        and re.search(r"(?<!\d)2020(?!\d)", name)
        and re.search(r"\bS0*1(?:[ ._-]|$)", name, re.IGNORECASE)
    ):
        source_episode = parse_episode(source.name, 1)
        if source_episode is not None and 1 <= source_episode <= 16:
            aliases = ("It's Okay to Not Be Okay", "Saikojiman Gwaenchana")
            return Rule(
                "its_okay_to_not_be_okay_2020", "live_action_episode", EASTERN_STAGING,
                ", ".join(aliases), aliases, 1, source_episode, year=2020, total=16,
            )

    if parsed and parsed[0] == 1 and (drama := KOREAN_DRAMA_BY_TITLE.get(norm(display_title(name)))):
        names, total = drama
        return Rule("korean_drama_2026", "live_action_episode", EASTERN_STAGING,
                    ", ".join(names), names, parsed[0], parsed[1], year=2026, total=total)

    if parsed and parsed[0] == 1 and high_korea_title(display_title(name)):
        return Rule(
            "high_korea", "live_action_episode", EASTERN_STAGING,
            ", ".join(HIGH_KOREA_TITLES), HIGH_KOREA_TITLES,
            parsed[0], parsed[1], year=2026, total=7,
        )

    final_table_matches = [
        re.match(r"^파이널[ ._-]*테이블[ ._-]*E0*(\d{1,2})(?=[ ._-]|$)", value, re.I)
        for value in (name, source.name)
    ]
    if all(final_table_matches) and final_table_matches[0].group(1) == final_table_matches[1].group(1):
        episode = int(final_table_matches[0].group(1))
        if 1 <= episode <= 12:
            aliases = ("Final Table", "파이널 테이블")
            return Rule(
                "final_table_2026", "live_action_episode", EASTERN_STAGING,
                ", ".join(aliases), aliases, 1, episode, year=2026, total=12,
            )

    if parsed and parsed[0] == 1 and norm(display_title(name)) in HUSBAND_2026_KEYS:
        return Rule(
            "the_husband_2026", "live_action_episode", EASTERN_STAGING,
            "The Husband, Gyeolhonui Wanseong", HUSBAND_2026_TITLES,
            parsed[0], parsed[1], year=2026, total=12,
        )

    if "merry berry love" in lower and parsed:
        return Rule(
            "merry_berry_love",
            "live_action_episode",
            EASTERN_STAGING,
            "Merry Berry Love",
            ("Merry Berry Love",),
            parsed[0],
            parsed[1],
            year=2026,
            total=10,
        )

    if "dynamite kiss" in lower and parsed:
        title = "Dynamite Kiss, Kissneun Gwenhee Haeseo!"
        return Rule(
            "dynamite_kiss_s01",
            "live_action_episode",
            EASTERN_STAGING,
            title,
            ("Dynamite Kiss", "Kissneun Gwenhee Haeseo!"),
            parsed[0],
            parsed[1],
            year=2025,
            total=14,
        )

    if "sacred jewel" in lower and parsed:
        title = "Sacred Jewel, Sinui Guseul"
        return Rule(
            "sacred_jewel_s01",
            "live_action_episode",
            EASTERN_STAGING,
            title,
            ("Sacred Jewel", "Sinui Guseul"),
            parsed[0],
            parsed[1],
            year=2026,
            total=14,
        )

    if "romelia senki" in lower or "romelia war chronicle" in lower:
        # The torrent title can describe a cour; read S01E## from its member.
        loose = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
        if loose and loose[0] == 1:
            title = "Romelia War Chronicle, Romelia Senki"
            return Rule(
                "romelia_senki_s01",
                "anime_episode",
                ANIME_STAGING,
                title,
                tuple(part.strip() for part in title.split(",")),
                1,
                loose[1],
                year=2026,
                total=24,
            )

    if "occultic;nine" in lower or "occultic nine" in lower:
        if client is not None:
            try:
                video_entries = [
                    entry for entry in client.files(str(info.get("hash") or ""))
                    if entry.get("priority", 1) > 0
                    and Path(str(entry.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
                ]
            except QbtError:
                video_entries = []
            episodes = {
                episode
                for entry in video_entries
                for parsed_entry in [loose_episode(str(entry.get("name") or ""))]
                for episode in [parsed_entry[1] if parsed_entry else None]
                if episode is not None
            }
            if len(video_entries) == 12 and episodes == set(range(1, 13)):
                return Rule(
                    "occultic_nine",
                    "anime_batch",
                    ANIME_FINAL,
                    "Occultic;Nine",
                    ("Occultic;Nine", "Occultic Nine"),
                    1,
                    12,
                    total=12,
                )
        episode = parsed[1] if parsed and parsed[0] == 1 else parse_episode(name, 1)
        if episode is None:
            episode = parse_episode(source.name, 1)
        if episode is None:
            loose = loose_episode(name) or loose_episode(source.name)
            episode = loose[1] if loose else None
        if episode is not None:
            return Rule(
                "occultic_nine",
                "anime_episode",
                ANIME_STAGING,
                "Occultic;Nine",
                ("Occultic;Nine", "Occultic Nine"),
                1,
                episode,
                total=12,
            )

    # Absolute batches need the same season mapping as individual episodes.
    # Use the multi-video episode route so the last number never implies completion.
    if "kusuriya no hitorigoto" in lower and (span := re.search(
        r"\(\s*(\d{1,3})\s*[-–—]\s*(\d{1,3})\s*\)", name
    )):
        first, last = map(int, span.groups())
        if client is None or not 1 <= first < last <= 72 or (first - 1) // 24 != (last - 1) // 24:
            return None
        season = (first - 1) // 24 + 1
        numbers = []
        for entry in qbt_video_entries(client, info):
            member = Path(entry["name"]).name
            match = re.fullmatch(
                r"(?i)(?:\[[^]]+\]\s*)?Kusuriya no Hitorigoto - (\d{1,3})(?:v\d+)?"
                r"(?:\s*(?:\(\d+p\)|\[[^]]+\]))*\.\w+", member,
            )
            if not match or parse_episode(member, season) is None:
                return None
            numbers.append(int(match[1]))
        if sorted(numbers) != list(range(first, last + 1)):
            return None
        aliases = ("Kusuriya no Hitorigoto", "The Apothecary Diaries")
        return Rule("kusuriya_no_hitorigoto_absolute", "anime_episode", ANIME_STAGING,
                    ", ".join(aliases), aliases, season, last - (season - 1) * 24,
                    year=2026 if season == 3 else None)

    if "kusuriya" in lower and parsed and parsed[0] == 3:
        title = "Kusuriya no Hitorigoto, The Apothecary Diaries"
        return Rule(
            "kusuriya_no_hitorigoto_s03",
            "anime_episode",
            ANIME_STAGING,
            title,
            tuple(part.strip() for part in title.split(",")),
            3,
            parsed[1],
            year=2026,
        )

    if "tougen anki" in lower and "nikko kegon" in lower:
        loose = parsed or loose_episode(name) or loose_episode(source.name)
        if loose:
            title = "Tougen Anki Nikko Kegon no Taki-hen, Tougen Anki Nikko Kegon Falls Arc"
            return Rule(
                "tougen_anki_nikko_kegon_s02",
                "anime_episode",
                ANIME_STAGING,
                title,
                tuple(part.strip() for part in title.split(",")),
                2,
                loose[1],
                year=2026,
            )

    if "kusuriya no hitorigoto" in lower and parsed is None:
        absolute = re.search(r"kusuriya\s+no\s+hitorigoto\s*-\s*(\d{1,3})(?!\d)", name, re.I)
        if absolute:
            number = int(absolute.group(1))
            if 1 <= number <= 24:
                season, episode = 1, number
            elif 25 <= number <= 48:
                season, episode = 2, number - 24
            elif 49 <= number <= 72:
                season, episode = 3, number - 48
            else:
                season = episode = 0
            if season:
                title = "Kusuriya no Hitorigoto, The Apothecary Diaries"
                return Rule(
                    "kusuriya_no_hitorigoto_absolute",
                    "anime_episode",
                    ANIME_STAGING,
                    title,
                    tuple(part.strip() for part in title.split(",")),
                    season,
                    episode,
                    year=2026 if season == 3 else None,
                )

    if "uchi no otouto-domo ga sumimasen" in lower and parsed is None:
        loose = loose_episode(name) or loose_episode(source.name)
        if loose:
            title = "Uchi no Otouto-domo ga Sumimasen, Please Excuse My Younger Brothers"
            return Rule(
                "uchi_no_otouto_domo_ga_sumimasen",
                "anime_episode",
                ANIME_STAGING,
                title,
                tuple(part.strip() for part in title.split(",")),
                1,
                loose[1],
                year=2026,
            )

    if "hotaru no yomeiri" in lower or "firefly wedding" in lower:
        episode = parsed[1] if parsed and parsed[0] == 1 else parse_episode(name, 1)
        if episode is None:
            episode = parse_episode(source.name, 1)
        if episode is not None:
            title = "Hotaru no Yomeiri, Firefly Wedding"
            aliases = ("Hotaru no Yomeiri", "Firefly Wedding")
            return Rule(
                "hotaru_no_yomeiri",
                "anime_episode",
                ANIME_STAGING,
                title,
                aliases,
                1,
                episode,
                year=2026,
            )

    if "toaru anbu" in lower or "a certain dark side" in lower:
        episode = parsed[1] if parsed and parsed[0] == 1 else parse_episode(name, 1)
        if episode is None:
            episode = parse_episode(source.name, 1)
        if episode is not None:
            title = "Toaru Anbu no Item, A Certain Dark Side's ITEM"
            aliases = ("Toaru Anbu no Item", "A Certain Dark Side's ITEM")
            return Rule(
                "toaru_anbu_no_item",
                "anime_episode",
                ANIME_STAGING,
                title,
                aliases,
                1,
                episode,
                year=2026,
            )

    if "lol last one laughing philippines" in lower and parsed:
        season, episode = parsed
        title = "LOL Last One Laughing Philippines"
        return Rule(
            "lol_last_one_laughing_philippines",
            "live_action_episode",
            EASTERN_STAGING,
            title,
            (title,),
            season,
            episode,
            year=2026,
        )

    if "brothers" in lower and "atvp" in lower and parsed and parsed[0] == 1 and 1 <= parsed[1] <= 8:
        return Rule(
            "brothers_apple_tv_2026",
            "live_action_episode",
            ws_root_for(source),
            "Brothers",
            ("Brothers",),
            parsed[0],
            parsed[1],
            year=2026,
            total=8,
        )

    if (
        "allyouneediskill" in norm(name)
        and re.search(r"(?<!\d)202[56](?!\d)", name)
    ):
        return Rule(
            "all_you_need_is_kill_2026",
            "anime_movie",
            ANIME_FINAL,
            "ALL YOU NEED IS KILL 2026",
            ("All You Need Is Kill",),
        )

    if "hotori.simply.wishing.for.hope" in lower:
        return Rule(
            "hotori",
            "anime_movie",
            ANIME_FINAL,
            "Hotori Simply Wishing For Hope 2005",
            ("Hotori Simply Wishing For Hope", "Hotori"),
        )
    if "junk.head.2022" in lower:
        return Rule(
            "junk_head",
            "anime_movie",
            ANIME_FINAL,
            "Junk Head 2022",
            ("Junk Head",),
            big=True,
        )

    normalized_name = norm(name)
    if any(
        alias in normalized_name
        for alias in ("monkeykingthevolcano", "qitiandashengzhihuoyanshan")
    ) and re.search(r"(?<!\d)2019(?!\d)", name):
        aliases = (
            "Monkey King The Volcano",
            "Qi Tian Da Sheng Zhi Huo Yan Shan",
        )
        matches = matching_dirs(EASTERN_MOVIE_ROOT, aliases, None)
        if len(matches) > 1:
            raise ValueError(
                f"multiple matching Monkey King: The Volcano movie directories: {', '.join(str(p) for p in matches)}"
            )
        root = matches[0] if matches else EASTERN_MOVIE_ROOT / (
            "Monkey King The Volcano, Qi Tian Da Sheng Zhi Huo Yan Shan 2019 [w0]"
        )
        return Rule(
            "monkey_king_the_volcano_2019",
            "eastern_movie_existing",
            root,
            "Monkey King The Volcano, Qi Tian Da Sheng Zhi Huo Yan Shan 2019",
            aliases,
            year=2019,
        )

    movie_year = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", name)
    if movie_year and parsed is None and parse_season_episode(source.name) is None:
        year = int(movie_year.group(1))
        if "ebenezer" in norm(name) and year == 2026:
            return Rule(
                "ebenezer_2026",
                "western_movie_existing",
                Path("/media/kyz/sshglashtor/_w2026/Ebenezer 2026 [w0]"),
                "Ebenezer 2026",
                ("Ebenezer",),
                year=year,
            )
        bucket = next(
            (
                parent
                for parent in source.parents
                if western_movie_year_bucket_matches(parent.name, year)
            ),
            None,
        )
        title = display_title(name)
        if bucket is not None and title:
            title_dir = next((parent for parent in source.parents if parent.parent == bucket), None)
            if title_dir is not None and str(year) in title_dir.name:
                folder_title = re.sub(r"\s*\[[^]]+\].*$", "", title_dir.name).strip()
                folder_title = re.sub(rf"(?<!\d){year}(?!\d)", " ", folder_title)
                folder_title = re.sub(r"\s+", " ", folder_title).strip(" ,.-")
                release_title = re.sub(rf"(?<!\d){year}(?!\d)", " ", title)
                release_title = re.sub(r"\s+", " ", release_title).strip(" ,.-")
                folder_tokens = {
                    token for token in re.findall(r"[a-z0-9]+", folder_title.casefold())
                    if token not in {str(year), "the", "a", "an"}
                }
                release_tokens = set(re.findall(r"[a-z0-9]+", name.casefold()))
                title_matches_folder = (
                    norm(title) in norm(title_dir.name)
                    or (
                        len(norm(release_title)) >= 8
                        and norm(release_title) in norm(folder_title)
                    )
                    or (bool(folder_tokens) and folder_tokens.issubset(release_tokens))
                )
            else:
                folder_title = ""
                title_matches_folder = False
            if title_dir is not None and title_matches_folder:
                return Rule(
                    "western_movie_already_routed",
                    "western_movie_existing",
                    title_dir,
                    folder_title or title,
                    (folder_title or title,),
                    year=year,
                )

    known = (
        ("9 11 days that shocked the world", "9 11 Days That Shocked the World", ("9 11 Days That Shocked the World",)),
        ("beyond the gates", "Beyond the Gates", ("Beyond the Gates",)),
        ("cops", "Cops", ("Cops",)),
        ("dark side of the ring", "Dark Side of the Ring", ("Dark Side of the Ring",)),
        ("impractical jokers", "Impractical Jokers", ("Impractical Jokers",)),
        ("the ark", "The Ark", ("The Ark",)),
        ("the bold and the beautiful", "The Bold and the Beautiful", ("The Bold and the Beautiful",)),
        (
            "the librarians the next chapter",
            "The Librarians The Next Chapter",
            ("The Librarians The Next Chapter",),
        ),
        (
            "the real housewives of london",
            "The Real Housewives of London",
            ("The Real Housewives of London",),
        ),
        ("the traitors au", "The Traitors AU", ("The Traitors AU",)),
        ("the young and the restless", "The Young and the Restless", ("The Young and the Restless",)),
    )
    for needle, display, aliases in known:
        title_match = needle in lower
        if needle == "cops":
            title_match = bool(re.match(r"^\s*(?:\[[^]]+\]\s*)?cops(?=$|[\s._-])", name, re.I))
        if title_match and parsed:
            season, episode = parsed
            return Rule(
                needle,
                "live_action_episode",
                ws_root_for(source),
                display,
                aliases,
                season,
                episode,
            )

    anime_aliases: tuple[str, ...] | None = None
    anime_display = ""
    if "otome game sekai wa mob" in lower or "trapped in a dating sim" in lower:
        anime_aliases = (
            "Otome Game Sekai wa Mob ni Kibishii Sekai desu",
            "Trapped in a Dating Sim The World of Otome Games is Tough for Mobs",
        )
        anime_display = ", ".join(anime_aliases)
    elif "hana-kimi" in lower or "hanazakari no kimitachi" in lower:
        anime_aliases = ("Hana-Kimi", "Hanazakari no Kimitachi e")
        anime_display = ", ".join(anime_aliases)
    elif "trapped in a dating sim" in lower:
        anime_aliases = ("Otome Game Sekai wa Mob ni Kibishii Sekai desu", "Trapped in a Dating Sim")
        anime_display = ", ".join(anime_aliases)

    if anime_aliases and parsed:
        season, episode = parsed
        if "otome game" in lower or "trapped in a dating sim" in lower:
            return Rule(
                "otome_game_sekai",
                "anime_episode",
                ANIME_STAGING,
                anime_display,
                anime_aliases,
                season,
                episode,
            )
        return Rule(
            "hana_kimi",
            "anime_episode",
            ANIME_STAGING,
            anime_display,
            anime_aliases,
            season,
            episode,
        )

    loose = parsed or parse_season_episode(source.name) or loose_episode(name) or loose_episode(source.name)
    anime_source = under_root(source, ANIME_STAGING) or under_root(source, ANIME_FINAL)
    if anime_source and loose:
        season, episode = loose
        # ``rule_for`` is also used by deterministic title-only/unit callers
        # that intentionally have no qB client. Full planning passes a client
        # and can use the torrent manifest to distinguish a batch from one
        # episode before matching an existing season folder.
        batch_end = batch_episode_end(client, info, season) if client is not None else None
        if batch_end is not None:
            title, aliases = known_anime_aliases(display_title(name))
            total = global_anime_season_total(f"{name} {source.parent.name}", season)
            wataten = aliases == WATATEN_ALIASES and season == 1
            if wataten:
                total = 12  # AniList 102680; HorribleSubs 13 is the separate OVA.
            batch_episodes = {
                parsed[1]
                for entry in qbt_video_entries(client, info)
                for parsed in [parse_season_episode(str(entry.get("name") or ""))]
                if parsed is not None and parsed[0] == season
            }
            complete_known_batch = (
                total is not None
                and batch_episodes == set(range(1, total + 1))
            )
            return Rule(
                "wataten_s01" if wataten else "generic_anime_batch",
                "anime_batch",
                ANIME_FINAL if complete_known_batch else ANIME_STAGING,
                title,
                aliases,
                season,
                batch_end,
                year=2019 if wataten else None,
                total=total,
                episodes=tuple(sorted(batch_episodes)),
            )
        existing_library = existing_library_episode_rule(info, source, name)
        if existing_library is not None:
            return existing_library
        title, aliases = known_anime_aliases(display_title(name))
        root = ANIME_FINAL if under_root(source, ANIME_FINAL) else ANIME_STAGING
        return Rule(
            "generic_anime_episode",
            "anime_episode",
            root,
            title,
            aliases,
            season,
            episode,
        )

    staging_root = next(
        (parent for parent in source.parents if parent.name in {"_es2sort", "_ws2sort", "_w2sort"}),
        None,
    )
    if staging_root is not None and loose:
        season, episode = loose
        title = display_title(name)
        eastern = staging_root.name == "_es2sort"
        # A selected pack member can omit the year in the pack's name.
        # Only reuse a season identity corroborated by its actual parent.
        parent = source.parent.parent
        pack = re.fullmatch(r"(.+) (?:19|20)\d{2}", title)
        nested_gap = (
            pack is not None and not eastern and parsed is None
            and parent.parent == ws_root_for(source)
            and re.search(rf"\bS0*{season}\b", name, re.I) is not None
            and parse_season_episode(source.name) == loose
            and norm(display_title(source.name)) == norm(pack[1])
            and norm(folder_base(parent.name)) == norm(f"{pack[1]} S{season:02d}")
        )
        if nested_gap:
            title = pack[1]
        aliases = OTHER_WAY_TITLES if not eastern and norm(title) in OTHER_WAY_KEYS else (title,)
        if not eastern and season == 1 and norm(title) in BEYOND_BARS_KEYS:
            aliases = BEYOND_BARS_TITLES
        if not eastern and season in (2, 3) and norm(title) in MAXTON_KEYS:
            aliases = MAXTON_TITLES
        return Rule(
            "nested_western_gap" if nested_gap else "generic_live_action_episode",
            "live_action_episode",
            staging_root if eastern else ws_root_for(source),
            aliases[0],
            aliases,
            season,
            episode,
            total=None if eastern else EXACT_WESTERN_TOTALS.get((norm(title), season)),
        )
    contextual = contextual_staging_rule(info, source, name)
    if contextual is not None:
        return contextual
    existing_library = existing_library_episode_rule(info, source, name)
    if existing_library is not None:
        return existing_library
    return None


def robot_girls_z_group_range(name: str) -> tuple[int, int] | None:
    normalized = norm(Path(name).stem)
    if "robotgirlsz" not in normalized or any(
        marker in normalized for marker in ("robotgirlszplus", "robotgirlszspecials")
    ):
        return None
    stem = Path(name).stem
    match = re.search(r"\(\s*0*(\d{1,2})\s*[-–—]\s*0*(\d{1,2})\s*\)", stem)
    if match is None:
        match = re.search(
            r"\s[-–—]\s*0*(\d{1,2})v\d+\s[-–—]\s*0*(\d{1,2})v\d+\s[-–—]\s*batch\b",
            stem,
            flags=re.IGNORECASE,
        )
    if match is None:
        return None
    first, last = int(match.group(1)), int(match.group(2))
    return (first, last) if (first, last) in {(1, 3), (4, 6), (7, 9)} else None


def robot_girls_z_legacy_root(source: Path) -> Path | None:
    for parent in source.parents:
        if parent.parent == ANIME_STAGING:
            return parent
    return None


def robot_girls_z_existing_batch_file(
    legacy: Path, content: Path, torrent_hash: str | None = None,
) -> Path | None:
    details = robot_girls_z_existing_batch_details(legacy, content, torrent_hash)
    if details["eligible"]:
        return Path(str(details["existing_batch"]))
    return None


def robot_girls_z_existing_batch_details(
    legacy: Path, content: Path, torrent_hash: str | None = None,
) -> dict[str, Any]:
    outside_files = [
        path for path in iter_videos(legacy)
        if not path_under(path, content)
    ]
    existing = outside_files[0] if len(outside_files) == 1 else None
    qbt_wrapper = content.name
    try:
        children = list(legacy.iterdir())
    except OSError:
        children = []
    partfiles = [
        child for child in children
        if child.is_file() and re.fullmatch(r"\.?[0-9a-f]{40}\.parts", child.name)
    ]
    expected_names = {existing.name, qbt_wrapper} if existing is not None else set()
    if partfiles:
        expected_names.add(partfiles[0].name)
    content_videos = list(iter_videos(content))
    content_spans = {robot_girls_z_group_range(path.name) for path in content_videos}
    checks = {
        "legacy_is_regular_dir": not legacy.is_symlink() and legacy.is_dir(),
        "content_is_regular_dir": not content.is_symlink() and content.is_dir(),
        "content_under_legacy": under_root(content, legacy),
        "one_video_outside_content": len(outside_files) == 1,
        "existing_file_is_01_03_deadfish": existing is not None
        and robot_girls_z_group_range(existing.name) == (1, 3)
        and "deadfish" in norm(existing.name),
        "partfile_count_safe": len(partfiles) <= 1,
        "partfile_not_symlink": all(not path.is_symlink() for path in partfiles),
        "partfile_matches_hash": not torrent_hash or not partfiles
        or partfiles[0].name in {f"{torrent_hash}.parts", f".{torrent_hash}.parts"},
        "children_are_expected": bool(expected_names)
        and not any(child.is_symlink() for child in children)
        and {child.name for child in children} == expected_names,
        "two_qbt_grouped_videos": len(content_videos) == 2,
        "qbt_spans_are_04_06_and_07_09": content_spans == {(4, 6), (7, 9)},
        "qbt_videos_not_symlinks": all(not path.is_symlink() for path in content_videos),
    }
    return {
        "eligible": all(checks.values()),
        "checks": checks,
        "outside_videos": [str(path) for path in outside_files],
        "content_videos": [
            {"path": str(path), "span": robot_girls_z_group_range(path.name)}
            for path in content_videos
        ],
        "children": sorted(child.name for child in children),
        "expected_children": sorted(expected_names),
        "existing_batch": str(existing) if existing is not None else "",
    }


def robot_girls_z_grouped_route_details(
    client: QbtClient, info: dict[str, Any], source: Path,
) -> dict[str, Any]:
    try:
        entries = client.files(str(info.get("hash") or ""))
    except QbtError:
        entries = []
    video_entries = [
        entry for entry in entries
        if Path(str(entry.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
    ]
    spans = [
        (robot_girls_z_group_range(str(entry.get("name") or "")), int(entry.get("priority", 1)))
        for entry in video_entries
    ]
    selected_spans = {span for span, priority in spans if priority > 0}
    skipped_spans = {span for span, priority in spans if priority <= 0}
    selected_nonvideo = [
        str(entry.get("name") or "") for entry in entries
        if int(entry.get("priority", 1)) > 0
        and Path(str(entry.get("name") or "")).suffix.lower() not in VIDEO_EXTENSIONS
    ]
    content = Path(str(info.get("content_path") or ""))
    legacy = robot_girls_z_legacy_root(source)
    existing_batch = (
        robot_girls_z_existing_batch_file(
            legacy, content, str(info.get("hash") or "").lower(),
        )
        if legacy is not None and content.is_dir()
        else None
    )
    checks = {
        "exact_title": norm(str(info.get("name") or source.name)) == norm(
            "[Tanoshi] Robot Girls Z 01-09 [BD 1080p Hi10P FLAC]"
        ),
        "three_video_entries": len(video_entries) == 3,
        "valid_spans": all(span is not None for span, _priority in spans),
        "selected_spans": selected_spans == {(4, 6), (7, 9)},
        "skipped_spans": skipped_spans == {(1, 3)},
        "no_selected_nonvideo": not selected_nonvideo,
        "legacy_root_found": legacy is not None,
        "legacy_root_name": legacy is not None
        and norm(legacy.name).startswith("robotgirlsz")
        and "robotgirlszplus" not in norm(legacy.name)
        and "robotgirlszspecials" not in norm(legacy.name),
        "content_under_legacy": legacy is not None and under_root(content, legacy),
        "existing_01_03_keeper": existing_batch is not None,
    }
    return {
        "eligible": all(checks.values()),
        "checks": checks,
        "entries": [
            {
                "name": str(entry.get("name") or ""),
                "priority": int(entry.get("priority", 1)),
                "span": robot_girls_z_group_range(str(entry.get("name") or "")),
            }
            for entry in video_entries
        ],
        "selected_nonvideo": selected_nonvideo,
        "legacy_root": str(legacy) if legacy is not None else "",
        "existing_batch": str(existing_batch) if existing_batch is not None else "",
        "keeper_details": (
            robot_girls_z_existing_batch_details(
                legacy, content, str(info.get("hash") or "").lower(),
            )
            if legacy is not None and content.is_dir()
            else None
        ),
    }


def complete(info: dict[str, Any]) -> bool:
    try:
        progress = float(info.get("progress", 0))
        left = int(info.get("amount_left", 1))
    except (TypeError, ValueError):
        return False
    return progress >= 0.999999 and left == 0


def is_hnime_scope(info: dict[str, Any], source: Path | None = None) -> bool:
    category = norm(str(info.get("category") or ""))
    if category in {"hnime", "hcollection"}:
        return True
    candidates = [source] if source is not None else []
    candidates.extend(
        Path(str(info.get(key) or ""))
        for key in ("content_path", "save_path")
        if info.get(key)
    )
    return any(any(part.casefold() == "_hnime" for part in path.parts) for path in candidates)


def source_for(client: QbtClient, info: dict[str, Any]) -> Path | None:
    content = str(info.get("content_path") or "")
    if content:
        videos = torrent_video_paths(client, info)
        return videos[0] if videos else None
    save = Path(str(info.get("save_path") or ""))
    name = str(info.get("name") or "")
    candidate = save / name
    if candidate.is_file() and is_video(candidate):
        return candidate
    return None


def qbt_single_video_matches(
    client: QbtClient, torrent_hash: str, destination: Path, expected_size: int,
) -> bool:
    videos = [
        item for item in client.files(torrent_hash)
        if int(item.get("size") or 0) > 0
        and Path(str(item.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
    ]
    return (
        len(videos) == 1
        and Path(str(videos[0].get("name") or "")).name == destination.name
        and int(videos[0].get("size") or 0) == expected_size
    )


def qbt_single_video_path_matches(
    client: QbtClient, torrent_hash: str, relative_path: Path, expected_size: int,
) -> bool:
    videos = [
        item for item in client.files(torrent_hash)
        if int(item.get("priority", 1)) > 0
        and int(item.get("size") or 0) > 0
        and Path(str(item.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
    ]
    if len(videos) != 1:
        return False
    listed = Path(str(videos[0].get("name") or ""))
    return (
        not listed.is_absolute()
        and ".." not in listed.parts
        and listed == relative_path
        and int(videos[0].get("size") or 0) == expected_size
    )


def matching_dirs(
    root: Path, aliases: tuple[str, ...], season: int | None, *,
    auxiliary_scope: str | None = None,
) -> list[Path]:
    alias_keys = {norm(alias) for alias in aliases if norm(alias)}
    if season == 1:
        for alias in aliases:
            legacy_s01 = re.search(r"\s+(?:S0*1|Season\s*0*1)\s*$", alias, re.IGNORECASE)
            if legacy_s01:
                base_alias = alias[:legacy_s01.start()].strip()
                if base_alias:
                    alias_keys.add(norm(base_alias))
    if alias_keys & OTHER_WAY_KEYS:
        alias_keys.update(OTHER_WAY_KEYS)
    matches: list[Path] = []
    indexed = _LIBRARY_INDEX is not None and indexed_path_is_fresh(root)
    if indexed:
        children = [
            Path(str(row["path"])) for row in indexed_children(root)
            if int(row.get("is_dir") or 0) == 1 and not Path(str(row["path"])).name.startswith(".")
        ]
    else:
        if not root.is_dir():
            return []
        try:
            children = [path for path in root.iterdir() if not path.name.startswith(".")]
        except OSError:
            return []
    for child in children:
        if auxiliary_scope is not None and episode_auxiliary_scope(child.name) != auxiliary_scope:
            continue
        title_text = folder_base(child.name)
        season_match = re.search(
            r"\b(?:S\s*0*\d{1,3}|Season\s*0*\d{1,3})\b",
            title_text,
            flags=re.IGNORECASE,
        )
        if season_match:
            season_number = int(re.search(r"\d+", season_match.group(0)).group(0))
            if season is not None and season_number != season:
                continue
            prefix = title_text[:season_match.start()]
            suffix = title_text[season_match.end():]
            if prefix.rstrip().endswith("(") and suffix.lstrip().startswith(")"):
                prefix = prefix.rstrip()[:-1].rstrip()
                suffix = suffix.lstrip()[1:]
            suffix = re.sub(r"\([^)]*(?:19|20)\d{2}[^)]*\)", " ", suffix)
            suffix = re.sub(r"\b(?:19|20)\d{2}\b", " ", suffix)
            suffix = re.sub(r"\b(?:KOREAN|JAPANESE|CHINESE|HINDI|FRENCH|SPANISH)\b", " ", suffix, flags=re.IGNORECASE)
            suffix = re.sub(r"\b(?:480p|720p|1080p|2160p|WEB[- ]?DL|WEBRip|BluRay|HEVC|x264|x265)\b.*$", " ", suffix, flags=re.IGNORECASE)
            if suffix.strip() and not suffix.lstrip().startswith(","):
                continue
            title_text = f"{prefix} {suffix}"
        elif season is not None:
            if season != 1 or re.search(
                r"\b(?:OVA|OAD|Specials?|Movie|Film|Shorts?)\b",
                title_text,
                re.IGNORECASE,
            ):
                continue
        # "I, Jack Wright" is one title, not the aliases "I" and "Jack Wright".
        if root in (WESTERN_FINAL, WESTERN_FINAL.parent / "_ws2sort"):
            title_text = re.sub(r"^I,\s+(?=\S)", "I ", title_text, flags=re.IGNORECASE)
        title_segments = [part.strip() for part in title_text.split(",")]
        title_segments.extend(
            part.strip() for part in re.findall(r"\(([^()]*)\)", title_text)
        )
        title_keys = {
            key
            for part in title_segments
            for key in (
                norm(part),
                norm(re.sub(r"\s+(?:19|20)\d{2}$", "", part).strip()),
            )
            if key
        }
        if not alias_keys.intersection(title_keys):
            continue
        if not child.is_dir():
            continue
        matches.append(child)
    return sorted(matches, key=lambda path: path.name)


def matching_brothers_2026_dirs(root: Path) -> list[Path]:
    """Avoid matching unrelated shows whose titles merely contain 'Brothers'."""
    prefix = re.compile(r"^Brothers S01 2026(?=\s|\[|=|$)", re.IGNORECASE)
    if _LIBRARY_INDEX is not None and indexed_path_is_fresh(root):
        children = [
            Path(str(row["path"])) for row in indexed_children(root)
            if int(row.get("is_dir") or 0) == 1 and prefix.search(Path(str(row["path"])).name)
        ]
        return sorted(children, key=lambda path: path.name)
    if not root.is_dir():
        return []
    try:
        return sorted(
            (path for path in root.iterdir() if path.is_dir() and prefix.search(path.name)),
            key=lambda path: path.name,
        )
    except OSError:
        return []


def library_video_count(folder: Path) -> int:
    if _LIBRARY_INDEX is not None and indexed_path_is_fresh(folder):
        return len(indexed_videos(folder))
    return len(iter_videos(folder))


def library_file_size(path: Path) -> int:
    row = indexed_entry(path)
    if _LIBRARY_INDEX is not None and row is not None and indexed_path_is_fresh(path.parent):
        try:
            current = path.stat()
            if (
                current.st_size == int(row.get("size") or 0)
                and current.st_mtime_ns // 1_000_000 == int(row.get("modifiedAt") or 0)
            ):
                return current.st_size
        except (OSError, TypeError, ValueError):
            return 1 << 62
    try:
        return path.stat().st_size
    except OSError:
        return 1 << 62


def episode_files(
    folder: Path, season: int, episode: int, aliases: Iterable[str] = (), *,
    auxiliary_scope: str | None = None,
) -> list[Path]:
    result: list[Path] = []
    expected_scope = auxiliary_scope or episode_auxiliary_scope(*aliases)
    if _LIBRARY_INDEX is not None and indexed_path_is_fresh(folder):
        files = [Path(str(row["path"])) for row in indexed_videos(folder)]
    else:
        files = iter_videos(folder)
    for path in files:
        name = path.name
        if episode_auxiliary_scope(name) != expected_scope:
            continue
        parsed = parse_season_episode(name)
        if parsed == (season, episode):
            result.append(path)
            continue
        if parse_episode(name, season) == episode:
            result.append(path)
            continue
        if parse_compact_episode(name, aliases, season) == episode:
            result.append(path)
            continue
        if re.search(rf"s0*{season}\D{{1,8}}0*{episode}(?:\D|$)", name, flags=re.IGNORECASE):
            result.append(path)
    return result


def preferred_files(folder: Path, season: int, episode: int, aliases: Iterable[str] = ()) -> list[Path]:
    return [
        path for path in episode_files(folder, season, episode, aliases) if group_of(path.name) in PREFERRED_GROUPS
    ]


def choose_preferred(source_group: str, source_size: int, existing: list[Path]) -> tuple[str, Path | None]:
    """Return keep-source/keep-existing and the existing winner when present."""
    if not existing:
        return "source", None
    ranked = sorted(existing, key=lambda path: path.stat().st_size if path.exists() else 1 << 62)
    winner = ranked[0]
    winner_group = group_of(winner.name)
    winner_size = winner.stat().st_size if winner.exists() else 1 << 62
    if source_group == "Judas" and winner_group in NON_JUDAS_PREFERRED:
        return ("source", winner) if source_size < int(winner_size * 0.9) else ("existing", winner)
    if winner_group == "Judas" and source_group in NON_JUDAS_PREFERRED:
        return "source", winner
    return ("source", winner) if source_size < winner_size else ("existing", winner)


def release_version(name: str) -> int:
    stem = Path(name).stem
    match = re.search(r"(?i)(?:^|[^a-z])v([2-9]|[1-9]\d+)(?!\d)", stem)
    if match:
        return int(match.group(1))
    if re.search(r"(?i)(?:^|[^a-z0-9])repack(?:$|[^a-z0-9])", stem):
        return 2
    return 1


def version_candidate(
    candidates: list[tuple[str, int, Path | None, bool]],
) -> tuple[str, int, Path | None, bool]:
    by_version: dict[int, list[tuple[str, int, Path | None, bool]]] = {}
    for candidate in candidates:
        by_version.setdefault(release_version(candidate[0]), []).append(candidate)
    # Never compound the allowance across successive revisions.
    baseline = min(item[1] for item in candidates)
    eligible = (
        min(items, key=lambda item: (item[1], item[3], item[0].casefold()))
        for _, items in sorted(by_version.items(), reverse=True)
    )
    return next(item for item in eligible if item[1] * 100 <= baseline * 110)


def english_subtitle_status(path: Path, *, check_untagged: bool = False) -> bool | None:
    for suffix in (".eng.srt", ".en.srt"):
        sidecar = path.with_name(path.stem + suffix)
        if sidecar.is_file() and sidecar.stat().st_size > 0:
            return True
    try:
        receipt = inspect_cached_receipt(path)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return None
    streams = receipt.get("english_subtitle_streams")
    if check_untagged and streams == []:
        # An unlabelled dialogue track can spare a full decode of a larger sibling.
        subtitles = receipt.get("subtitle_streams", [])
        tracks = [s for s in subtitles
                  if s.get("codec") == "subrip" and not s.get("forced")
                  and s.get("language") in ("", "und")]
        if len(tracks) > 1:
            defaults = [s for s in subtitles if s.get("default")]
            if len(defaults) != 1:
                return False
            # Sample the default, or its immediate dialogue companion after a forced track.
            # Only the text inspection below can establish an English signal.
            sample = defaults[0]["index"] + int(bool(defaults[0].get("forced")))
            tracks = [s for s in tracks if s["index"] == sample]
        if len(tracks) == 1:
            from inspect_embedded_subtitle import inspect_embedded_subtitle
            try:
                with PinnedPaths([path]) as pins:
                    evidence = inspect_embedded_subtitle(
                        pins.resolve(path), tracks[0]["index"],
                        pass_fds=tuple(pins.fds.values()), display_path=path,
                    )
                    pins.recheck()
                return evidence["cue_count"] >= 100 and evidence["english_signal"]
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                return None
    return bool(streams) if isinstance(streams, list) else None


def explicit_audio_edition(name: str) -> str | None:
    tokens = set(re.findall(r"[a-z0-9]+", name.casefold()))
    if "dual" in tokens:
        return "dual"
    if "jpn" in tokens and not (tokens & {"multi", "multiaudio"}):
        return "jpn-only"
    return None


def choose_episode_keeper(
    source_group: str, source_size: int, existing: list[Path], source_name: str = "",
    source_path: Path | None = None, *, judas_expanded_title: bool = True,
    strict_uncensored: bool = False,
) -> tuple[str, Path | None, list[Path]]:
    """Choose a canonical copy and return all existing files that should lose."""
    source_edition = release_edition_status(
        f"{source_name} {source_path.parent.name}" if source_path is not None else source_name
    )
    if strict_uncensored and source_edition == "unknown" and any(
        release_edition_status(f"{path.name} {path.parent.name}") == "censored"
        for path in existing
    ):
        return "review", None, []
    explicitly_uncensored = [
        path for path in existing if release_edition_status(f"{path.name} {path.parent.name}") == "uncensored"
    ]
    if source_edition == "uncensored" and not explicitly_uncensored:
        return "source", None, [
            path for path in existing
            if release_edition_status(f"{path.name} {path.parent.name}") == "censored"
        ]
    if source_edition != "uncensored" and explicitly_uncensored:
        preferred_uncensored = [
            path for path in explicitly_uncensored if group_of(path.name) in PREFERRED_GROUPS
        ]
        pool = preferred_uncensored or explicitly_uncensored
        keeper = min(pool, key=lambda path: (path.stat().st_size, str(path).casefold()))
        return "existing", keeper, []

    if source_group == "Judas" and existing and not judas_expanded_title:
        preferred_existing = [
            path for path in existing if group_of(path.name) in NON_JUDAS_PREFERRED
        ]
        keeper, _ = choose_existing_episode_keeper(preferred_existing or existing)
        return "existing", keeper, [path for path in existing if path != keeper]

    original_existing = list(existing)
    source_audio = explicit_audio_edition(source_name)
    existing_audio = {path: explicit_audio_edition(path.name) for path in existing}
    if source_audio == "dual" and existing and all(
        edition == "jpn-only" for edition in existing_audio.values()
    ):
        return "source", None, original_existing
    if source_audio == "jpn-only":
        dual_existing = [path for path, edition in existing_audio.items() if edition == "dual"]
        if dual_existing:
            keeper = min(dual_existing, key=lambda path: (path.stat().st_size, str(path).casefold()))
            return "existing", keeper, [path for path in original_existing if path != keeper]

    source_subtitles = english_subtitle_status(source_path) if source_path is not None else None
    existing_subtitles = {path: english_subtitle_status(path) for path in existing}
    english_existing = [path for path in existing if existing_subtitles[path] is True]
    if source_subtitles is True:
        if not english_existing and all(status is False for status in existing_subtitles.values()):
            return "source", None, original_existing
        if english_existing:
            existing = english_existing
    elif source_subtitles is False and english_existing:
        keeper, _ = choose_existing_episode_keeper(english_existing)
        return "existing", keeper, [path for path in original_existing if path != keeper]

    by_group: dict[str, list[Path]] = {}
    for path in existing:
        by_group.setdefault(group_of(path.name), []).append(path)

    source_wins_group = False
    source_compared = False
    if source_name and source_group != "Other" and by_group.get(source_group):
        selected = version_candidate([
            (str(path), path.stat().st_size, path, False)
            for path in by_group[source_group]
        ] + [(source_name, source_size, None, True)])
        source_compared = True
        source_wins_group = selected[3]

    group_winners: dict[str, Path] = {}
    for group, paths in by_group.items():
        if group == source_group and source_compared and source_wins_group:
            continue
        if group == "Other":
            group_winners[group] = min(paths, key=lambda path: path.stat().st_size)
            continue
        selected = version_candidate([
            (str(path), path.stat().st_size, path, False) for path in paths
        ])
        assert selected[2] is not None
        group_winners[group] = selected[2]

    preferred = [path for group, path in group_winners.items() if group in PREFERRED_GROUPS]
    if source_compared and not source_wins_group:
        comparison = preferred if preferred else list(group_winners.values())
        if not comparison:
            return "source", None, original_existing
        keeper = min(comparison, key=lambda path: path.stat().st_size)
        return "existing", keeper, [path for path in original_existing if path != keeper]

    source_is_preferred = source_group in PREFERRED_GROUPS
    if source_is_preferred:
        comparison = [path for path in preferred if group_of(path.name) != source_group]
    elif preferred:
        keeper = min(preferred, key=lambda path: path.stat().st_size)
        return "existing", keeper, [path for path in original_existing if path != keeper]
    else:
        comparison = list(group_winners.values())

    if not comparison:
        return "source", None, original_existing
    winner, keeper = choose_preferred(source_group, source_size, comparison)
    if winner == "source":
        return "source", None, original_existing
    return "existing", keeper, [path for path in original_existing if path != keeper]


def plan_anime_movie_duplicate(
    rule: Rule, source: Path, existing_dirs: Iterable[Path], managed_paths: Iterable[Path],
) -> tuple[str, Path | None, list[Path]] | None:
    """Select a keeper only for the explicitly mapped All You Need Is Kill film."""
    if rule.key != "all_you_need_is_kill_2026":
        return None
    existing: list[Path] = []
    seen: set[str] = set()
    for folder in existing_dirs:
        for candidate in iter_videos(folder):
            if same_file_identity(source, candidate):
                continue
            key = str(candidate.resolve())
            if key not in seen:
                seen.add(key)
                existing.append(candidate)
    if not existing:
        return None
    if len(existing) != 1:
        raise ValueError("canonical anime movie folder has multiple candidate video files")
    keeper = existing[0]
    if any(same_file_identity(keeper, managed) for managed in managed_paths):
        raise ValueError("canonical anime movie keeper is still managed by another qB torrent")
    return choose_episode_keeper(
        group_of(source.name), source.stat().st_size, existing, source.name,
    )


def release_edition_status(name: str) -> str:
    if re.search(r"(?i)(?:(?:^|[^a-z0-9])uncensored|=unc)(?:$|[^a-z0-9])", name):
        return "uncensored"
    normalized = norm(name)
    if "ironclad" in normalized and any(
        norm(alias) in normalized
        for alias in ("Dark Summoner to Dekiteiru", "I'm Dating a Dark Summoner")
    ):
        return "uncensored"
    if re.search(r"(?i)(?:^|[^a-z0-9])censored(?:$|[^a-z0-9])|=cen(?:$|[^a-z0-9])", name):
        return "censored"
    if requires_uncensored_edition((name,)) and "subsplease" in normalized:
        return "censored"
    return "unknown"


def requires_uncensored_edition(values: Iterable[str]) -> bool:
    return any(
        "darksummoner" in norm(value) or "imdatingadarksummoner" in norm(value)
        for value in values
    )


def choose_existing_episode_keeper(existing: list[Path]) -> tuple[Path, list[Path]]:
    """Choose one established keeper across detached copies of the same episode."""
    if not existing:
        raise ValueError("cannot select a keeper from an empty episode group")
    by_group: dict[str, list[Path]] = {}
    for path in existing:
        by_group.setdefault(group_of(path.name), []).append(path)

    group_winners: list[Path] = []
    for group, paths in by_group.items():
        if group == "Other":
            group_winners.append(min(paths, key=lambda path: (path.stat().st_size, str(path).casefold())))
            continue
        winner = version_candidate([
            (str(path), path.stat().st_size, path, False) for path in paths
        ])
        assert winner[2] is not None
        group_winners.append(winner[2])

    preferred = [path for path in group_winners if group_of(path.name) in PREFERRED_GROUPS]
    candidates = preferred or group_winners
    keeper = min(candidates, key=lambda path: (path.stat().st_size, str(path).casefold()))
    return keeper, [path for path in existing if path != keeper]


def judas_has_expanded_title(name: str, aliases: Iterable[str]) -> bool:
    normalized_name = norm(name)
    keys = {norm(alias) for alias in aliases}
    # Full titles can be short in both languages. Do not extend the exception
    # to arbitrary short release aliases or titles containing the same words.
    title = norm(display_title(name))
    if title in {"aonohako", "bluebox"} and title in keys:
        return True
    return any(len(key) >= 12 and key in normalized_name for key in keys)


def episode_rule_title_keys(rule: Rule) -> frozenset[str]:
    titles = [*rule.aliases, *rule.display.split(",")]
    return frozenset(key for title in titles if (key := norm(title)))


def episode_auxiliary_scope(*values: object) -> str:
    """Keep named Omake material separate from the main season's episode numbers."""
    if any(re.search(r"\bomake\b", str(value), flags=re.IGNORECASE) for value in values):
        return "omake"
    return "main"


def choose_qbt_episode_keeper(
    candidates: list[tuple[dict[str, Any], Path, str]],
) -> Path | None:
    """Choose a playable edition, preferring uncensored and preferred release groups."""
    if not candidates:
        return None

    def edition_status(candidate: tuple[dict[str, Any], Path, str]) -> str:
        info, source, _group = candidate
        qbt_title = str(info.get("name") or "")
        return release_edition_status(f"{qbt_title} {source.stem} {source.parent.name}")

    statuses = {edition_status(candidate) for candidate in candidates}
    strict_uncensored = requires_uncensored_edition(
        f"{candidate[0].get('name') or ''} {candidate[1].name}" for candidate in candidates
    )
    if strict_uncensored and "unknown" in statuses and "censored" in statuses:
        return None
    if "uncensored" in statuses:
        pool = [candidate for candidate in candidates if edition_status(candidate) == "uncensored"]
    elif len(statuses) > 1:
        return None
    else:
        pool = candidates
    by_group: dict[str, list[tuple[str, int, Path | None, bool]]] = {}
    for info, source, group in pool:
        by_group.setdefault(group, []).append((
            str(info.get("name") or source.name), source.stat().st_size, source, False,
        ))
    group_winners = [version_candidate(releases) for releases in by_group.values()]
    preferred = [item for item in group_winners if group_of(item[0]) in PREFERRED_GROUPS]
    selection = preferred or group_winners
    winner = min(selection, key=lambda item: (item[1], item[0].casefold()))
    return winner[2]


def remux_keepers(manifest, folder):
    """Candidates only: require a separate, hash-bound review before deletion."""
    keepers = []
    seen = set()
    for member in manifest:
        name = member["name"]
        target = folder / name
        episode = member["episode"]
        if (not isinstance(episode, int) or episode <= 0 or episode in seen
                or Path(name).name != name or Path(member["source"]) != ANIME_STAGING / name
                or Path(member["destination"]) != target or target.is_symlink() or not target.is_file()):
            raise ValueError("remux requires unique flat same-name episodes")
        size = target.stat().st_size
        if min(size, member["size"]) <= 0 or abs(size - member["size"]) > 1024:
            raise ValueError("remux size difference exceeds metadata allowance")
        seen.add(episode)
        keepers.append(dict(episode=episode, path=str(target), size=size, group=group_of(name),
                            require_remux_review=True))
    if not keepers:
        raise ValueError("empty remux manifest")
    return keepers


def batch_owner_check(managed_paths: list[Path]):
    """Resolve owners once per planning decision. Apply rechecks live paths."""
    @lru_cache(maxsize=1)
    def owners():
        return {path.resolve() for path in managed_paths}

    def overlaps(candidate: Path) -> bool:
        if not managed_paths:
            return False
        resolved = candidate.resolve()
        return any(resolved.is_relative_to(owner) or owner.is_relative_to(resolved)
                   for owner in owners())

    return overlaps


def plan_qbt_batch_duplicate_keepers(
    manifest: list[dict[str, Any]], rule: Rule, existing_dirs: list[Path],
    managed_paths: list[Path],
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """Plan qB batch deletion only when every member loses to an existing copy."""
    if not manifest:
        return None
    qbt_sources = {Path(str(member.get("source") or "")).resolve() for member in manifest}
    existing_by_episode: dict[int, list[Path]] = {}
    seen_dirs: set[Path] = set()
    for folder in existing_dirs:
        if not folder.is_dir() or folder.resolve() in seen_dirs:
            continue
        seen_dirs.add(folder.resolve())
        for video in iter_videos(folder):
            if not merge_member_matches_rule(video, rule):
                continue
            if video.resolve() in qbt_sources:
                continue
            episode = episode_key_for_rule(video, rule)
            if episode is not None:
                existing_by_episode.setdefault(episode, []).append(video)

    keepers: list[dict[str, Any]] = []
    losers: set[str] = set()
    owned = batch_owner_check(managed_paths)
    seen_episodes: set[int] = set()
    for member in manifest:
        name = str(member.get("name") or "")
        episode = episode_key_for_rule(Path(name), rule)
        size = int(member.get("size") or 0)
        if episode is None or episode in seen_episodes or size <= 0:
            return None
        seen_episodes.add(episode)
        candidates = existing_by_episode.get(episode, [])
        if not candidates:
            return None
        winner, keeper, discarded = choose_episode_keeper(
            group_of(name), size, candidates, name,
            strict_uncensored=requires_uncensored_edition(rule.aliases),
        )
        if winner != "existing" or keeper is None:
            return None
        if owned(keeper):
            return None
        keepers.append({
            "episode": episode,
            "path": str(keeper),
            "size": keeper.stat().st_size,
            "group": group_of(keeper.name),
        })
        losers.update(str(path) for path in discarded if path not in managed_paths)

    if len(seen_episodes) != len(manifest):
        return None
    return sorted(keepers, key=lambda item: int(item["episode"])), sorted(losers)


def plan_qbt_batch_source_wins(
    manifest: list[dict[str, Any]], rule: Rule, existing_dirs: list[Path],
    managed_paths: list[Path],
) -> list[Path] | None:
    """Return exact old copies to remove when every matching episode loses to qB."""
    if not manifest:
        return None
    qbt_sources = {Path(str(member.get("source") or "")).resolve() for member in manifest}
    source_by_episode: dict[int, dict[str, Any]] = {}
    for member in manifest:
        episode = episode_key_for_rule(Path(str(member.get("name") or "")), rule)
        size = int(member.get("size") or 0)
        if episode is None or size <= 0 or episode in source_by_episode:
            return None
        source_by_episode[episode] = member

    existing_by_episode: dict[int, list[Path]] = {}
    seen_dirs: set[Path] = set()
    for folder in existing_dirs:
        if not folder.is_dir() or folder.resolve() in seen_dirs:
            continue
        seen_dirs.add(folder.resolve())
        for video in iter_videos(folder):
            if not merge_member_matches_rule(video, rule):
                continue
            if video.resolve() in qbt_sources:
                continue
            episode = episode_key_for_rule(video, rule)
            if episode in source_by_episode:
                existing_by_episode.setdefault(episode, []).append(video)

    losers: set[Path] = set()
    owned = batch_owner_check(managed_paths)
    for episode, paths in existing_by_episode.items():
        member = source_by_episode[episode]
        winner, _, discarded = choose_episode_keeper(
            group_of(str(member["name"])), int(member["size"]), paths,
            str(member["name"]),
            strict_uncensored=requires_uncensored_edition(rule.aliases),
        )
        if winner != "source":
            return None
        if any(owned(path) for path in discarded):
            return None
        losers.update(discarded)
    return sorted(losers, key=lambda path: str(path).casefold())


def is_numbered_batch_extra(name: str) -> bool:
    path = Path(name)
    if (path.parts[:-1] == ("[project-gxs] Hyakko [10bit 720p]",)
            and path.name == "[project-gxs] Hyakko - OVA [10bit DVD 480p] [6C5A8CAF].mkv"):
        return True
    return (
        len(path.parts) > 1
        and path.parts[0].casefold() in {"extra", "extras"}
        and re.search(r"(?i)(?:^|[^a-z0-9])(?:ncop|nced|op|ed)\d*(?:$|[^a-z0-9])", path.stem) is not None
    )


def plan_qbt_batch_keepers(
    manifest: list[dict[str, Any]], rule: Rule, existing_dirs: list[Path],
    managed_paths: list[Path], destination_dir: Path,
    existing_only: dict[int, Path] | None = None,
) -> tuple[list[dict[str, Any]], list[Path], list[str]] | None:
    """Choose one preferred/smallest keeper per episode across qB and detached files."""
    if not manifest:
        return None
    existing_only = existing_only or {}
    source_by_episode: dict[int, dict[str, Any]] = {}
    qbt_sources = {Path(str(member.get("source") or "")).resolve() for member in manifest}
    extra_names: set[str] = set()
    for member in manifest:
        name = str(member.get("name") or "")
        episode = episode_key_for_rule(Path(name), rule)
        size = int(member.get("size") or 0)
        if size <= 0:
            return None
        if episode is None:
            if not is_numbered_batch_extra(name) or name in extra_names:
                return None
            relative = Path(name)
            destination = Path(str(member.get("destination") or ""))
            if destination.exists() or any((folder / relative).is_file() for folder in existing_dirs):
                return None
            extra_names.add(name)
            continue
        if episode in source_by_episode:
            return None
        source_by_episode[episode] = member
    if not source_by_episode:
        return None

    owned = batch_owner_check(managed_paths)
    existing_by_episode: dict[int, list[Path]] = {}
    seen_dirs: set[Path] = set()
    for folder in existing_dirs:
        if not folder.is_dir() or folder.resolve() in seen_dirs:
            continue
        seen_dirs.add(folder.resolve())
        for video in iter_videos(folder):
            if not merge_member_matches_rule(video, rule):
                continue
            if video.resolve() in qbt_sources:
                continue
            episode = episode_key_for_rule(video, rule)
            if episode in source_by_episode or episode in existing_only:
                if owned(video):
                    return None
                existing_by_episode.setdefault(episode, []).append(video)

    keepers: list[dict[str, Any]] = []
    existing_losers: set[Path] = set()
    qbt_losers: list[str] = []
    for episode in sorted(set(source_by_episode) | set(existing_only)):
        member = source_by_episode.get(episode)
        if member is None:
            candidates = existing_by_episode.get(episode, [])
            keeper = existing_only[episode]
            if len(candidates) != 1 or candidates[0] != keeper or owned(keeper):
                return None
            destination = destination_dir / keeper.name
            if destination.exists() and destination != keeper:
                return None
            keepers.append({
                "episode": episode,
                "origin": "existing",
                "name": keeper.name,
                "path": str(keeper),
                "destination": str(destination),
                "size": keeper.stat().st_size,
                "group": group_of(keeper.name),
                "sha256": planned_keeper_digest(keeper),
            })
            continue
        name = str(member["name"])
        size = int(member["size"])
        candidates = existing_by_episode.get(episode, [])
        winner, keeper, discarded = choose_episode_keeper(
            group_of(name), size, candidates, name,
            strict_uncensored=requires_uncensored_edition(rule.aliases),
        )
        if winner == "source":
            keepers.append({
                "episode": episode,
                "origin": "qbt",
                "name": name,
                "path": str(member["destination"]),
                "size": size,
                "group": group_of(name),
            })
            existing_losers.update(discarded)
            continue
        if keeper is None:
            return None
        keeper_destination = destination_dir / keeper.name
        matching_member = source_by_episode[episode]
        colliding_members = [
            source for source in manifest
            if Path(str(source["destination"])) == keeper_destination
        ]
        if keeper_destination.exists() and keeper_destination != keeper:
            return None
        if colliding_members and (
            len(colliding_members) != 1
            or Path(str(colliding_members[0]["destination"]))
            != Path(str(matching_member["destination"]))
        ):
            return None
        keepers.append({
            "episode": episode,
            "origin": "existing",
            "name": name,
            "path": str(keeper),
            "destination": str(keeper_destination),
            "size": keeper.stat().st_size,
            "group": group_of(keeper.name),
            "sha256": planned_keeper_digest(keeper),
        })
        existing_losers.update(discarded)
        qbt_losers.append(name)

    if (len(keepers) != len(source_by_episode) + len(existing_only)
            or len({item["episode"] for item in keepers}) != len(keepers)):
        return None
    return keepers, sorted(existing_losers, key=lambda path: str(path).casefold()), qbt_losers


def mixed_story_order(rule: Rule) -> bool:
    # MeGusta S06E15/E18 match TBK E08/E23; numbers cannot prove duplicates.
    return rule.key == "miraculous" and rule.season == 6


def same_story_release(source: Path, other: Path) -> bool:
    # Restrict automatic comparisons to resolution variants of the same release.
    def key(path: Path) -> str:
        return re.sub(r"(?<=\.)(720|1080)p(?=\.)", "resolution", path.name.casefold())
    return group_of(source.name) == "MeGusta" and key(source) == key(other)


def planner_keeper_pass(path: Path) -> bool | None:
    # Even verify(cache_only=True) waits for inflight jobs and can hash the file.
    try:
        if inspect_cached_receipt(path).get("full_decode") == "pass":
            return True
    except ValueError:
        try:
            failure = cached_failure_for_identity(path, path.stat(), decode_profile())
            if failure and not failure.get("legacy_profile_unknown"):
                return False
        except (OSError, ValueError, sqlite3.Error):
            pass
    except (OSError, KeyError, TypeError, sqlite3.Error):
        pass
    return None


def qbt_episode_duplicate_losers(
    candidates: list[tuple[dict[str, Any], Path]], client: QbtClient | None = None,
    *, resolved_rules: dict[tuple[str, Path], Rule | None] | None = None,
) -> dict[str, Path | None]:
    """Map duplicates to cached keepers. None reserves an alternate, never deletes it."""
    # A streamed singleton still gets the normal library collision check in build_plan.
    if len(candidates) < 2:
        return {}

    # A unique episode cannot lose to another qB entry. Avoid a second library
    # lookup for it here; build_plan still checks the library for every winner.
    eligible = []
    seen = set()
    repeated = set()
    for info, source in candidates:
        if not source.is_file():
            continue
        if client is not None:
            try:
                if len(qbt_video_entries(client, info)) != 1:
                    continue
            except QbtError:
                continue
        rule = rule_for(client, info, source)
        if resolved_rules is not None and info.get("hash"):
            resolved_rules[(str(info["hash"]).lower(), source)] = rule
        if (
            rule is None
            or mixed_story_order(rule)
            or rule.kind not in {"anime_episode", "live_action_episode"}
            or rule.season is None
            or rule.episode is None
        ):
            continue
        title_keys = episode_rule_title_keys(rule)
        if not title_keys:
            continue
        key = (rule.kind, rule.season, rule.episode)
        if key in seen:
            repeated.add(key)
        seen.add(key)
        eligible.append((key, info, source, rule, title_keys))

    # Resolve folders only when aliases cannot establish the group. Keep this
    # cache local: the library may change between plans.
    @lru_cache(maxsize=None)
    def route_key(rule: Rule, source: Path) -> str:
        try:
            return str(destination_for(rule, source)[0]).casefold()
        except (OSError, ValueError):
            return ""

    grouped: list[list[tuple[dict[str, Any], Path, str, Rule, frozenset[str]]]] = []
    for key, info, source, rule, title_keys in eligible:
        if key not in repeated:
            continue
        auxiliary_scope = episode_auxiliary_scope(
            str(info.get("name") or source.name), source.stem, source.parent.name,
        )
        def same_route(members):
            target = route_key(rule, source)
            return bool(target) and all(route_key(item[3], item[1]) == target for item in members)

        candidate = (info, source, group_of(str(info.get("name") or source.name)), rule, title_keys)
        matches = [
            episode_group for episode_group in grouped
            if all(
                item[3].kind == rule.kind
                and item[3].season == rule.season
                and item[3].episode == rule.episode
                and (item[3].year is None or rule.year is None or item[3].year == rule.year)
                and episode_auxiliary_scope(
                    item[0].get("name") or "", item[1].stem, item[1].parent.name,
                ) == auxiliary_scope
                for item in episode_group
            )
            and (
                title_keys.intersection(set.intersection(*(set(item[4]) for item in episode_group)))
                or same_route(episode_group)
            )
        ]
        if not matches:
            grouped.append([candidate])
            continue
        combined = [item for episode_group in matches for item in episode_group]
        common_keys = set(title_keys)
        for episode_group in matches:
            common_keys.intersection_update(set.intersection(*(set(item[4]) for item in episode_group)))
        if not common_keys and not same_route(combined):
            grouped.append([candidate])
            continue
        combined.append(candidate)
        grouped = [episode_group for episode_group in grouped if episode_group not in matches]
        grouped.append(combined)

    losers: dict[str, Path | None] = {}
    for members in grouped:
        if len(members) < 2:
            continue
        playable_members: list[tuple[dict[str, Any], Path, str, Rule]] = []
        group_names = {member[2] for member in members}
        versions = {release_version(str(member[0].get("name") or member[1].name)) for member in members}
        editions = {
            release_edition_status(
                f"{member[0].get('name') or ''} {member[1].stem} {member[1].parent.name}"
            )
            for member in members
        }
        comparable_groups = (len(group_names) == 1 and "Other" not in group_names) or (
            group_names <= PREFERRED_GROUPS and "Judas" not in group_names
        )
        fast_keeper: Path | None = None
        # A repack revision only outranks older releases from its own group.
        preferred = [m for m in members if m[2] in NON_JUDAS_PREFERRED]
        if (len(preferred) == 1 and len(editions) == 1
                and group_names - NON_JUDAS_PREFERRED <= {"ToonHub", "MeGusta", "Judas"}
                and all(preferred[0][1].stat().st_size < m[1].stat().st_size
                        for m in members if m is not preferred[0])):
            fast_keeper = preferred[0][1]
        elif comparable_groups and len(versions) == 1 and len(editions) == 1:
            fast_keeper = choose_qbt_episode_keeper([
                (member[0], member[1], member[2]) for member in members
            ])
        if fast_keeper is not None:
            fast_member = next(member for member in members if member[1] == fast_keeper)
            passed = planner_keeper_pass(fast_keeper)
            if passed is None:
                for info, source, *_ in members:
                    if source != fast_keeper and info.get("hash"):
                        losers[info["hash"].lower()] = None
                continue
            members_to_check = [member for member in members if member[1] != fast_keeper]
            if passed:
                playable_members.append((fast_member[0], fast_keeper, fast_member[2], fast_member[3]))
                # Only skip alternatives if the selected copy also covers English.
                if english_subtitle_status(fast_keeper, check_untagged=group_names == {"MeGusta"}) is True:
                    members_to_check = []
        else:
            members_to_check = members
        for info, source, group, rule, _ in members_to_check:
            passed = planner_keeper_pass(source)
            if passed is None:
                # Missing evidence is not a failed decode. Never discard an
                # untested revision or edition in favour of a cached sibling.
                for sibling, *_ in members:
                    if sibling.get("hash"):
                        losers[sibling["hash"].lower()] = None
                playable_members.clear()
                break
            if passed:
                playable_members.append((info, source, group, rule))
        if not playable_members:
            continue
        # Judas is a preferred option for complete batches, but a single-episode
        # Judas release must not displace an available ASW/SubsPlease/Trix copy.
        if any(group in NON_JUDAS_PREFERRED for _, _, group, _ in playable_members):
            playable_members = [
                candidate for candidate in playable_members if candidate[2] != "Judas"
            ]
        playable = [candidate[:3] for candidate in playable_members]
        keeper_path = choose_qbt_episode_keeper(playable)
        if keeper_path is None:
            continue
        for info, source, _, _, _ in members:
            if source != keeper_path and not same_file_identity(source, keeper_path):
                torrent_hash = str(info.get("hash") or "").lower()
                if torrent_hash:
                    losers[torrent_hash] = keeper_path
    return losers


def cleanup_snapshot(paths: Iterable[Path], *, preview: bool = False) -> str:
    entries = []
    digest = planned_keeper_digest if preview else sha256_file
    for path in sorted(set(paths)):
        if path.is_file():
            entries.append({"path": str(path), "size": path.stat().st_size, "sha256": digest(path)})
    return json.dumps(entries, separators=(",", ":"))


def merge_cleanup_snapshots(row: dict[str, str], snapshots: Iterable[str]) -> None:
    # Keep the first reviewed digest. Apply still checks ownership, size and bytes.
    entries = {Path(e["path"]): e for e in cleanup_entries(row.get("cleanup_extras", "[]"))}
    for snapshot in snapshots:
        for entry in cleanup_entries(snapshot):
            path = Path(entry["path"])
            if entries.setdefault(path, entry) != entry:
                raise ValueError(f"cleanup target changed during planning: {path}")
    row["cleanup_extras"] = json.dumps([entries[p] for p in sorted(entries)], separators=(",", ":"))


def append_cleanup_snapshot(row: dict[str, str], paths: Iterable[Path]) -> None:
    merge_cleanup_snapshots(row, [cleanup_snapshot(paths)])


def batch_empty_directory_plan(roots: Iterable[Path], files_to_remove: Iterable[Path]) -> list[str]:
    removable = {path.resolve() for path in files_to_remove}
    directories: set[Path] = set()
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            descendants = list(root.rglob("*"))
        except OSError:
            continue
        if any(path.is_symlink() for path in descendants):
            continue
        files = {path.resolve() for path in descendants if path.is_file()}
        if not files.issubset(removable):
            continue
        directories.update(path for path in descendants if path.is_dir())
        directories.add(root)
    return [str(path) for path in sorted(directories, key=lambda item: (-len(item.parts), str(item)))]


def planned_keeper_digest(path: Path) -> str:
    # Planning only: apply independently hashes the keeper before any cleanup.
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        return sha256_file(path)
    identity = stat_identity(path, before)
    try:
        digest = cached_digest_for_identity(path, before) or preview_digest(identity)
        if digest and re.fullmatch(r"[0-9a-f]{64}", digest):
            return digest
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        pass
    digest = sha256_file(path)
    if stat_identity(path, path.lstat()) != identity:
        raise ValueError(f"file changed during batch preview: {path}")
    try:
        preview_digest(identity, digest)
    except (OSError, sqlite3.Error, OverflowError):
        pass  # A cache write failure must not invalidate the freshly computed digest.
    return digest


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cleanup_entries(raw: str) -> list[dict[str, Any]]:
    entries = json.loads(raw or "[]")
    if not isinstance(entries, list):
        raise ValueError("cleanup snapshot is not a list")
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("path") or not entry.get("sha256"):
            raise ValueError("cleanup snapshot entry is incomplete")
    return entries


def exclude_cleanup_keeper(raw: str, keeper: Path) -> str:
    """Never treat the selected destination file as a duplicate cleanup target."""
    keeper_path = keeper.resolve()
    entries = [
        entry
        for entry in cleanup_entries(raw)
        if Path(str(entry["path"])).resolve() != keeper_path
    ]
    return json.dumps(entries, separators=(",", ":"))


def verify_cleanup_entries(raw: str, managed_paths: list[Path]) -> list[dict[str, Any]]:
    entries = cleanup_entries(raw)
    managed = {path.resolve() for path in managed_paths}
    for entry in entries:
        path = Path(str(entry["path"]))
        if path.resolve() in managed:
            raise ValueError(f"cleanup target is still qB-managed: {path}")
        if not path.is_file() or path.stat().st_size != int(entry["size"]):
            raise ValueError(f"cleanup target missing or size changed: {path}")
        if sha256_file(path) != entry["sha256"]:
            raise ValueError(f"cleanup target hash changed: {path}")
    return entries


def rebase_cleanup_snapshot(raw: str, old_root: Path, new_root: Path, require_under_old: bool = False) -> str:
    """Rebase frozen duplicate paths after a detached parent directory rename."""
    rebased: list[dict[str, Any]] = []
    for original in cleanup_entries(raw):
        entry = dict(original)
        old_path = Path(str(entry["path"]))
        if not path_under(old_path, old_root):
            if require_under_old:
                raise ValueError(f"cleanup target is outside the renamed directory: {old_path}")
            candidate = old_path
        else:
            relative = old_path.resolve().relative_to(old_root.resolve())
            candidate = old_path if old_path.exists() else new_root / relative
        if not candidate.is_file() or candidate.stat().st_size != int(entry["size"]):
            raise ValueError(f"cleanup target missing or size changed after directory rename: {candidate}")
        if sha256_file(candidate) != entry["sha256"]:
            raise ValueError(f"cleanup target hash changed after directory rename: {candidate}")
        entry["path"] = str(candidate)
        rebased.append(entry)
    return json.dumps(rebased, separators=(",", ":"))


def rebase_merge_cleanup_snapshot(
    raw: str, old_roots: Iterable[Path], new_root: Path, *, allow_missing: bool = False,
) -> str:
    roots = tuple(dict.fromkeys(Path(root) for root in old_roots if Path(root).is_absolute()))
    rebased: list[dict[str, Any]] = []
    for original in cleanup_entries(raw):
        entry = dict(original)
        old_path = Path(str(entry["path"]))
        old_root = next((root for root in roots if path_under(old_path, root)), None)
        if old_root is not None:
            frozen = json.dumps([entry], separators=(",", ":"))
            relative = old_path.relative_to(old_root)
            candidate = old_path if old_path.is_file() else new_root / relative
            if allow_missing and not candidate.exists() and not candidate.is_symlink():
                entry["path"] = str(candidate)
            else:
                entry = cleanup_entries(rebase_cleanup_snapshot(frozen, old_root, new_root))[0]
        rebased.append(entry)
    return json.dumps(rebased, separators=(",", ":"))


def exclude_merge_cleanup_items(serialized: str, cleanup_raw: str) -> str:
    """Do not move a reviewed duplicate that the same apply will delete."""
    cleanup_paths = {
        os.path.normpath(str(entry["path"]))
        for entry in cleanup_entries(cleanup_raw)
    }
    kept = []
    for item in filter(None, serialized.split("|")):
        mode, source_text, destination_text = item.split("=>", 2)
        source = os.path.normpath(source_text)
        destination = os.path.normpath(destination_text)
        if source in cleanup_paths or (mode == "move" and destination in cleanup_paths):
            continue
        kept.append(item)
    return "|".join(kept)


def delete_cleanup_entries(raw: str, client: QbtClient, *,
                           receipts: list[dict[str, Any]] | None = None) -> list[Path]:
    if not cleanup_entries(raw):
        return []
    entries = verify_cleanup_entries(raw, current_qbt_paths(client))
    removed: list[Path] = []
    for entry in entries:
        path = Path(str(entry["path"]))
        path.unlink()
        removed.append(path)
        if receipts is not None:
            receipts.append({key: entry[key] for key in ("path", "size", "sha256")})
    return removed


def plan_reviewed_directory_extras(root: Path) -> dict[str, Any]:
    root = Path(root)
    if not root.is_absolute() or root == Path("/") or root.is_symlink() or not root.is_dir():
        raise ValueError(f"cleanup root must be an existing absolute media directory: {root}")
    inventory: list[dict[str, Any]] = []
    directories = [root]
    files: list[Path] = []
    for path in sorted(root.rglob("*"), key=str):
        if path.is_symlink():
            raise ValueError(f"cleanup root contains a symlink; preserve for review: {path}")
        info = path.lstat()
        if path.is_dir():
            directories.append(path)
            inventory.append({
                "path": str(path), "kind": "directory", "device": info.st_dev, "inode": info.st_ino,
            })
        elif path.is_file():
            files.append(path)
            inventory.append({
                "path": str(path), "kind": "file", "size": info.st_size,
                "mtime_ns": info.st_mtime_ns, "device": info.st_dev, "inode": info.st_ino,
            })
        else:
            raise ValueError(f"cleanup root contains a special file; preserve for review: {path}")

    extras: list[Path] = []
    for path in files:
        relative = path.relative_to(root)
        suffix = path.suffix.casefold()
        screenshot = (
            any(part.casefold() == "screens" for part in relative.parts[:-1])
            and re.fullmatch(r"screen\d{4}\.(?:jpg|jpeg|png)", path.name, re.IGNORECASE) is not None
        )
        torrent_marker = (
            suffix == ".txt"
            and path.stat().st_size < 1024
            and re.fullmatch(r"Torrent Downloaded From\s+.+\.txt", path.name, re.IGNORECASE) is not None
        )
        if ((suffix == ".nfo" and path.stat().st_size <= 65536)
                or torrent_marker
                or screenshot):
            extras.append(path)

    extra_set = {str(path) for path in extras}
    removable_dirs: list[Path] = []
    removable_set: set[str] = set()
    for directory in sorted(directories, key=lambda path: (-len(path.parts), str(path))):
        descendants = [entry for entry in inventory if path_under(Path(str(entry["path"])), directory)]
        all_files_reviewed = all(
            entry["kind"] != "file" or str(entry["path"]) in extra_set
            for entry in descendants
        )
        all_child_dirs_removable = all(
            entry["kind"] != "directory" or entry["path"] == str(directory)
            or entry["path"] in removable_set
            for entry in descendants
        )
        if all_files_reviewed and all_child_dirs_removable:
            removable_dirs.append(directory)
            removable_set.add(str(directory))

    return {
        "schema": 1,
        "root": str(root),
        "inventory": inventory,
        "cleanup_entries": cleanup_snapshot(extras),
        "remove_dirs": [str(path) for path in removable_dirs],
        "state": "planned",
        "removed_files": [],
        "removed_dirs": [],
    }


def append_directory_auxiliary_cleanup(row: dict[str, str], roots: Iterable[Path]) -> None:
    merge_cleanup_snapshots(row, (
        plan_reviewed_directory_extras(root)["cleanup_entries"]
        for root in sorted(set(roots), key=str)
    ))


def reviewed_directory_cleanup_plan_path(path: Path) -> Path:
    result = Path(path)
    return result if result.is_absolute() else REPO / result


def load_reviewed_directory_cleanup_plan(path: Path) -> dict[str, Any]:
    plan_path = reviewed_directory_cleanup_plan_path(path)
    payload = read_state_payload(plan_path)
    if payload is None:
        raise FileNotFoundError(f"missing reviewed directory cleanup checkpoint: {plan_path}")
    value = json.loads(payload.decode("utf-8"))
    if not isinstance(value, dict) or value.get("schema") != 1:
        raise ValueError(f"invalid reviewed directory cleanup checkpoint: {plan_path.name}")
    return value


def save_reviewed_directory_cleanup_plan(path: Path, plan: dict[str, Any]) -> None:
    plan_path = reviewed_directory_cleanup_plan_path(path)
    write_state_payload(plan_path, json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def reviewed_directory_cleanup_inventory_matches(plan: dict[str, Any]) -> bool:
    root = Path(str(plan["root"]))
    if root.is_symlink():
        return False
    expected = [dict(entry) for entry in plan.get("inventory", [])]
    removed = set(plan.get("removed_files", [])) | set(plan.get("removed_dirs", []))
    expected = [entry for entry in expected if entry.get("path") not in removed]
    if not root.exists():
        return not expected
    current = plan_reviewed_directory_extras(root)["inventory"]
    return current == expected


def apply_reviewed_directory_extras(path: Path, client: QbtClient) -> dict[str, Any]:
    plan = load_reviewed_directory_cleanup_plan(path)
    if plan.get("state") in {"applied", "verified"}:
        return plan
    root = Path(str(plan["root"]))
    with PinnedPaths([root], write=True) as pins:
        pins.resolve(root)
        owners = [info for info in client.info() if qbt_owns_path(info, root, client)]
        if owners:
            names = ", ".join(str(info.get("hash") or info.get("name") or "unknown") for info in owners)
            raise ValueError(f"cleanup root remains qB-owned; preserving files: {names}")
        if not reviewed_directory_cleanup_inventory_matches(plan):
            raise ValueError(f"cleanup directory changed after preview; preserving it: {root}")

        for entry in cleanup_entries(plan.get("cleanup_entries", "[]")):
            target = Path(str(entry["path"]))
            if str(target) in plan["removed_files"]:
                if target.exists():
                    raise ValueError(f"previously removed cleanup file reappeared: {target}")
                continue
            delete_cleanup_entries(json.dumps([entry], separators=(",", ":")), client)
            plan["removed_files"].append(str(target))
            plan["state"] = "applying"
            save_reviewed_directory_cleanup_plan(path, plan)
            pins.recheck()

        for directory_text in plan.get("remove_dirs", []):
            directory = Path(str(directory_text))
            if directory_text in plan["removed_dirs"]:
                if directory.exists():
                    raise ValueError(f"previously removed cleanup directory reappeared: {directory}")
                continue
            remove_empty_source_directory(directory, current_qbt_paths(client), qbt_media_paths([]))
            plan["removed_dirs"].append(directory_text)
            plan["state"] = "applying"
            save_reviewed_directory_cleanup_plan(path, plan)
            pins.recheck()

        plan["state"] = "applied"
        save_reviewed_directory_cleanup_plan(path, plan)
        pins.recheck()
    return plan


def verify_reviewed_directory_extras(path: Path, client: QbtClient) -> dict[str, Any]:
    plan = load_reviewed_directory_cleanup_plan(path)
    if plan.get("state") not in {"applied", "verified"}:
        raise ValueError(f"reviewed cleanup has not been applied: {plan.get('state')}")
    root = Path(str(plan["root"]))
    if any(Path(str(entry["path"])).exists() for entry in cleanup_entries(plan.get("cleanup_entries", "[]"))):
        raise ValueError(f"reviewed cleanup files remain under: {root}")
    if any(Path(directory).exists() for directory in plan.get("remove_dirs", [])):
        raise ValueError(f"reviewed empty source directories remain under: {root}")
    if any(qbt_owns_path(info, root, client) for info in client.info()):
        raise ValueError(f"qB acquired ownership of the reviewed cleanup root: {root}")
    plan["state"] = "verified"
    save_reviewed_directory_cleanup_plan(path, plan)
    return plan


def pending_save_dirs(infos: Iterable[dict[str, Any]]) -> set[Path]:
    # Incomplete content can be on another disk until qB finishes the transfer.
    return {path for info in infos if not complete(info)
            if (path := Path(info.get("save_path") or "")).is_absolute()}


def defer_marker(old: Path, target: Path, *, nested_episode: int | None = None,
                 verified_total: int | None = None, pending_saves=()) -> bool:
    """Keep reviewed integrity paths and live download destinations stable."""
    reviewed = json.loads(os.getenv("QBT_DEFER_MARKER_DIRS", "[]"))
    reserved = old.parent == target.parent and old in pending_saves
    if not reserved and (not isinstance(reviewed, list) or str(old) not in reviewed):
        return False
    if target.parent != old.parent:
        # Flatten the last nested gap without relocating active integrity paths.
        total, watch, suffix = folder_marker_metadata(old.name)
        if total is None:
            total = verified_total
        return (
            nested_episode is not None and total is not None and 1 <= nested_episode <= total
            and old.parent == WESTERN_FINAL.parent / "_ws2sort"
            and target == WESTERN_FINAL / f"{folder_base(old.name)} [{total}E{watch}]{suffix}"
            and parse_marker(old.name) == set(range(1, total + 1)) - {nested_episode}
        )
    # Keep the denominator and watch state in the identity; only coverage can grow.
    pattern = r"\[[-,\d]+(of(?:_|\d+E)w\w+)\]"
    before = re.subn(pattern, r"[\1]", old.name)
    after = re.subn(pattern, r"[\1]", target.name)
    return before == after and before[1] == 1 and parse_marker(old.name) < parse_marker(target.name)


def destination_for(
    rule: Rule, source: Path | None = None, *, additional_episodes: set[int] | None = None,
    exclude_source_folder: bool = False, pending_saves=(),
) -> tuple[Path, Path, Path | None, set[int], list[Path]]:
    """Return destination, old primary directory, prior episodes, and merge sources."""
    if (rule.kind in {"anime_episode", "anime_batch"} and rule.season == 1
            and rule.total is None and "Kyoto Teramachi Sanjou no Holmes" in rule.aliases):
        # TV Tokyo's 2018-09-24 finale is episode 12. Coverage is checked below.
        rule = replace(rule, total=12)
    if rule.kind in {
        "anime_movie_existing", "western_movie_existing", "eastern_movie_existing",
    }:
        return rule.root, rule.root, None, set(), []

    def legacy_cartoon_dirs() -> list[Path]:
        if rule.kind not in {"anime_episode", "anime_batch"} or rule.root != ANIME_STAGING:
            return []
        keys = {norm(alias) for alias in rule.aliases}
        peers: list[Path] = []
        for bucket in ("_ws2sort", "_w2sort"):
            root = WESTERN_FINAL.parent / bucket
            candidates = {
                str(Path(entry["path"])): Path(entry["path"])
                for entry in indexed_children(root) if entry.get("is_dir")
            }
            # A previous apply can create a destination before its ClickHouse
            # path sync completes. Reconcile just this root's child names so a
            # retry merges into that folder instead of planning a third one.
            candidates.update({str(peer): peer for peer in filesystem_child_directories(root)})
            for peer in candidates.values():
                label = re.fullmatch(r"(.+) S(\d+)(?: (?:19|20)\d{2})?", folder_base(peer.name), re.I)
                if (label and int(label[2]) == rule.season and norm(label[1]) in keys
                        and (indexed_videos(peer) or iter_videos(peer))):
                    peers.append(peer)
        return peers

    def legacy_cartoon_target(old: Path | None, complete: bool) -> Path | None:
        if old is None or old.parent.name not in {"_ws2sort", "_w2sort"}:
            return None
        if complete:
            raise ValueError(
                f"completed cartoon season in western staging needs guarded cross-mount promotion: {old}"
            )
        return old.parent

    def choose_existing_season_target(
        target: Path, candidates: list[Path], old: Path | None,
    ) -> tuple[Path | None, list[Path]]:
        if target in candidates:
            return None, [path for path in candidates if path != target]
        return old if old is not None and old != target else None, [
            path for path in candidates if path != old
        ]

    if rule.key == "wonder_egg_special":
        target = rule.root / f"{rule.display} [1Ew0]"
        for root in (ANIME_FINAL, ANIME_STAGING):
            for folder in matching_dirs(root, rule.aliases, None):
                if source is None or folder != source.parent:
                    raise ValueError(f"existing Wonder Egg Priority special: {folder}")
        if target.exists():
            raise ValueError(f"occupied special destination: {target}")
        return target, target, None, set(), []

    if rule.kind == "anime_movie":
        auxiliary_scope = (
            episode_auxiliary_scope(source.name, source.parent.name) if source is not None else None
        )
        matches = matching_dirs(rule.root, rule.aliases, None, auxiliary_scope=auxiliary_scope)
        if len(matches) > 1:
            raise ValueError(f"multiple matching movie directories: {', '.join(str(p) for p in matches)}")
        old = matches[0] if matches else None
        suffix = "[w0]"
        if rule.big:
            suffix += "=big2reencode"
        target = rule.root / f"{rule.display} {suffix}"
        return target, target, old if old and old != target else None, set(), []

    if rule.kind == "eastern_movie":
        if rule.year is None:
            raise ValueError("eastern movie route is missing its release year")
        matches = known_movie_dirs(rule.root, rule.aliases, rule.year)
        if len(matches) > 1:
            canonical = norm(f"{rule.display} {rule.year}")
            canonical_matches = [
                folder for folder in matches
                if norm(folder_base(folder.name)) == canonical
            ]
            if len(canonical_matches) != 1:
                raise ValueError(
                    f"multiple existing folders for {rule.display} {rule.year}: "
                    f"{', '.join(str(path) for path in matches)}"
                )
            raise ValueError(
                f"canonical eastern movie folder and alternate folder both exist for "
                f"{rule.display} {rule.year}: {', '.join(str(path) for path in matches)}"
            )
        old = matches[0] if matches else None
        suffix = "[w0]=raw" if rule.key == "known_eastern_film_the8yearengagement" else "[w0]"
        target = rule.root / f"{rule.display} {rule.year} {suffix}"
        return target, target, old if old and old != target else None, set(), []

    if rule.key == "robot_girls_z_s01_grouped_batch":
        if source is None:
            raise ValueError("Robot Girls Z grouped batch source is unresolved")
        legacy = robot_girls_z_legacy_root(source)
        if legacy is None or robot_girls_z_existing_batch_file(
            legacy, source.parent,
        ) is None:
            raise ValueError("Robot Girls Z 01-03 keeper is not in its exact staging container")
        matches = [
            *matching_dirs(ANIME_FINAL, rule.aliases, None),
            *matching_dirs(ANIME_STAGING, rule.aliases, None),
        ]
        if matches != [legacy]:
            raise ValueError(
                "Robot Girls Z has another title/season directory or its existing staging folder changed"
            )
        target = ANIME_FINAL / "Robot Girls Z, Robotto Garuzu Zetto S01 2014 [9Ew0]"
        if target.exists():
            raise ValueError(f"Robot Girls Z canonical target already exists: {target}")
        return target, target, None, set(), [legacy]

    if rule.key == "robot_girls_z_specials":
        if source is None or not source.is_file() or len(source.parents) < 2:
            raise ValueError("Robot Girls Z Specials source file is unresolved")
        current = source.parents[1]
        if (
            not under_root(current, ANIME_FINAL)
            or not current.name.endswith("=check")
            or norm("Robot Girls Z Specials") not in norm(current.name)
        ):
            raise ValueError("Robot Girls Z Specials is not under its exact checked _as folder")
        target = current.with_name(current.name[:-len("=check")])
        if target.exists():
            raise ValueError(f"checked and unchecked Robot Girls Z Specials folders both exist: {target}")
        return target, target, None, set(), []

    if rule.kind == "anime_batch":
        auxiliary_scope = (
            episode_auxiliary_scope(source.name, source.parent.name) if source is not None else None
        )
        matches = matching_dirs(
            ANIME_FINAL, rule.aliases, rule.season, auxiliary_scope=auxiliary_scope,
        )
        matches += matching_dirs(
            ANIME_STAGING, rule.aliases, rule.season, auxiliary_scope=auxiliary_scope,
        )
        legacy_matches = legacy_cartoon_dirs()
        if legacy_matches:
            if matches or len({path.parent for path in legacy_matches}) != 1:
                folders = sorted({str(path) for path in (*matches, *legacy_matches)})
                raise ValueError(
                    "cartoon season exists in multiple library roots; reconcile exact folders before routing: "
                    + ", ".join(folders)
                )
            matches = legacy_matches
        if source is not None:
            matches = [path for path in matches if not path_under(source, path)]
        if rule.key == "wataten_s01":
            matches = [path for path in matches if episode_set(path, 1, rule.aliases) != {13}]
        old = None
        merge_sources: list[Path] = []
        if matches:
            scored = [
                (episode_set(path, rule.season or 1, rule.aliases), library_video_count(path), path)
                for path in matches
            ]
            scored.sort(key=lambda item: (len(item[0]), item[1], item[2].name), reverse=True)
            old = scored[0][2]
            merge_sources = [path for path in matches if path != old]
        covered_episodes = set(rule.episodes) or set(range(1, (rule.episode or 0) + 1))
        if old:
            covered_episodes.update(episode_set(old, rule.season or 1, rule.aliases))
        existing_final_marker = (
            re.search(r"\[\d+Ew[A-Za-z0-9]+\]", old.name, re.IGNORECASE)
            if old and old.parent == ANIME_FINAL else None
        )
        existing_final_coverage = (
            existing_final_marker is not None
            and covered_episodes == episode_set(old, rule.season or 1, rule.aliases)
        )
        batch_complete = (
            rule.total is not None
            and covered_episodes == set(range(1, rule.total + 1))
        ) or existing_final_coverage
        legacy_root = legacy_cartoon_target(old, batch_complete)
        target_root = ANIME_FINAL if batch_complete else legacy_root or rule.root
        year_suffix = (
            f" {rule.year}"
            if rule.key in {
                "zoku_sayonara_zetsubou_sensei_s02",
                "zan_sayonara_zetsubou_sensei_s03",
                "the_girl_who_leapt_through_space_s01",
                "robot_girls_z_plus_s01",
                "wataten_s01",
                "ko_beast_ova",
                "future_gpx_cyber_formula_s01",
            } and rule.year is not None
            else ""
        )
        suffix = (
            folder_marker_metadata(old.name)[2]
            if old and target_root == ANIME_STAGING else ""
        )
        watch_state = folder_marker_metadata(old.name)[1] if old else "w0"
        if rule.key == "generic_anime_batch" and old:
            old_year = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", old.name)
            if old_year:
                year_suffix = f" {old_year.group(0)}"
        marker = (
            existing_final_marker.group(0)
            if existing_final_coverage and existing_final_marker
            else format_episode_marker(
                covered_episodes, watch_state=watch_state, total=rule.total,
            )
        )
        target = target_root / (
            f"{rule.display} S{rule.season or 1:02d}{year_suffix} {marker}{suffix}"
        )
        rename_from, merge_sources = choose_existing_season_target(target, matches, old)
        return target, target, rename_from, set(), merge_sources

    assert rule.season is not None and rule.episode is not None
    search_roots = [rule.root]
    if rule.key == "the_husband_2026":
        search_roots = [
            EASTERN_FINAL, rule.root,
            WESTERN_FINAL.parent / "_ws2sort", WESTERN_FINAL.parent / "_w2sort",
        ]
    elif rule.kind == "anime_episode" and rule.root == ANIME_STAGING:
        search_roots = [ANIME_FINAL, ANIME_STAGING]
    elif rule.kind == "live_action_episode" and rule.root.name == "_ws2sort":
        search_roots = [WESTERN_FINAL, rule.root]
    elif rule.kind == "live_action_episode" and rule.root.name == "_es2sort":
        search_roots = [EASTERN_FINAL, rule.root]
    matches: list[Path] = []
    auxiliary_scope = (
        episode_auxiliary_scope(source.name, source.parent.name) if source is not None else None
    )
    for search_root in search_roots:
        if rule.key == "brothers_apple_tv_2026":
            matches.extend(matching_brothers_2026_dirs(search_root))
        else:
            matches.extend(matching_dirs(
                search_root, rule.aliases, rule.season, auxiliary_scope=auxiliary_scope,
            ))
    legacy_matches = legacy_cartoon_dirs()
    if legacy_matches:
        if matches or len({path.parent for path in legacy_matches}) != 1:
            folders = sorted({str(path) for path in (*matches, *legacy_matches)})
            raise ValueError(
                "cartoon season exists in multiple library roots; reconcile exact folders before routing: "
                + ", ".join(folders)
            )
        matches = legacy_matches
    if rule.key == "nested_western_gap" and (source is None or matches != [source.parent.parent]):
        raise ValueError("nested season pack requires exactly one matching parent")
    if rule.key in {"the_husband_2026", "high_korea", "korean_drama_2026"}:
        keys = {norm(alias) for alias in rule.aliases}
        for bucket in ("_ws2sort", "_w2sort"):
            for entry in indexed_children(WESTERN_FINAL.parent / bucket):
                if not entry.get("is_dir"):
                    continue
                peer = Path(entry["path"])
                label = re.fullmatch(r"(.+) S(\d+)(?: (?:19|20)\d{2})?", folder_base(peer.name), re.I)
                if (label and int(label[2]) == rule.season and norm(label[1]) in keys
                        and indexed_videos(peer) and peer not in matches):
                    kind = "cartoon" if rule.kind == "anime_episode" else "eastern"
                    raise ValueError(f"existing western staging season requires {kind} reconciliation: {peer}")
    if rule.key == "existing_library_episode_continuation":
        previous_episode = rule.episode - 1
        matches = [
            path for path in matches
            if previous_episode in episode_set(path, rule.season, rule.aliases)
        ]
        if not matches:
            raise ValueError("the season folder containing the preceding episode is no longer present")
    if exclude_source_folder and source is not None:
        matches = [path for path in matches if not path_under(source, path)]
    old = None
    merge_sources: list[Path] = []
    all_existing_eps: set[int] = set()
    if matches:
        scored = [
            (episode_set(path, rule.season, rule.aliases), library_video_count(path), path)
            for path in matches
        ]
        union = set().union(*(item[0] for item in scored))
        scored.sort(key=lambda item: (len(item[0]), item[1], item[2].name), reverse=True)
        _, _, best_path = scored[0]
        old = best_path
        all_existing_eps = union
        merge_sources = [path for path in matches if path != old]
    existing_eps = all_existing_eps or (
        episode_set(old, rule.season, rule.aliases) if old else set()
    )
    if mixed_story_order(rule):
        if merge_sources:
            raise ValueError("verify story identities before merging mixed episode orders")
        if old:
            return old, old, None, existing_eps, []
    all_eps = existing_eps | {rule.episode} | (additional_episodes or set())
    # Live-action E00 specials belong with the season but do not extend its regular range.
    if rule.kind == "live_action_episode" and 0 in all_eps and len(all_eps) > 1:
        all_eps.discard(0)
    total, watch_state, suffix = folder_marker_metadata(old.name) if old else (None, "w0", "")
    if rule.total is not None:
        total = rule.total
        if all_eps and max(all_eps) > total:
            raise ValueError(f"episode {max(all_eps)} exceeds known season total {total}; verify numbering")
    elif rule.kind == "anime_episode" and total is not None and rule.episode > total:
        # A new episode invalidates an older folder's completion claim.
        total = None
    completed_final_duplicate = (
        rule.kind == "anime_episode"
        and old is not None
        and old.parent == ANIME_FINAL
        and rule.episode in existing_eps
        and all_eps == existing_eps
        and re.search(r"\[\d+Ew[A-Za-z0-9]+\]", old.name, flags=re.IGNORECASE) is not None
    )
    anime_complete = (
        rule.kind == "anime_episode"
        and total is not None
        and all_eps == set(range(1, total + 1))
    )
    legacy_root = legacy_cartoon_target(old, anime_complete)
    if completed_final_duplicate:
        target_root = ANIME_FINAL
    elif rule.kind == "anime_episode":
        target_root = legacy_root or ANIME_STAGING
    else:
        target_root = old.parent if old else rule.root
    year = rule.year
    if old:
        season_markers = list(re.finditer(rf"\sS0*{rule.season}(?=\D|$)", old.name, re.IGNORECASE))
        season_suffix = old.name[season_markers[-1].end():] if season_markers else ""
        existing_year = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", season_suffix)
        if existing_year is None:
            existing_year = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", old.name)
        if existing_year:
            year = int(existing_year.group(0))
    western_complete = (
        rule.kind == "live_action_episode"
        and rule.root.name in {"_ws2sort", "_w2sort"}
        and total is not None
        and all_eps == set(range(1, total + 1))
    )
    eastern_complete = (
        rule.kind == "live_action_episode"
        and rule.root == EASTERN_STAGING
        and total is not None
        and all_eps == set(range(1, total + 1))
    )
    if anime_complete:
        target_root = ANIME_FINAL
    elif western_complete:
        target_root = WESTERN_FINAL
    elif eastern_complete:
        target_root = EASTERN_FINAL
    display = rule.display
    if old and rule.key not in {
        "final_table_2026",
        "the_husband_2026",
        "its_okay_to_not_be_okay_2020",
        "vertex_force_s01",
        "superman_and_lois",
        "yowaki_max_s01",
        "ace_of_diamond_act_ii_s02",
        "my_girlfriends_friend_s01",
        "ranma_2024",
        "ranma_2024_s03",
        "kanata_kara_s01",
    }:
        season_matches = list(re.finditer(rf"\sS0*{rule.season}(?=\D|$)", old.name, re.IGNORECASE))
        if season_matches:
            season_match = season_matches[-1]
            old_title = old.name[:season_match.start()].strip()
            rule_alias_keys = {norm(alias) for alias in rule.aliases if norm(alias)}
            trailing_title = norm(old.name[season_match.end():])
            if len(rule_alias_keys) > 1 and norm(old_title) in rule_alias_keys:
                display = rule.display
            elif any(norm(alias) and norm(alias) in trailing_title for alias in rule.aliases):
                display = ", ".join(rule.aliases)
            else:
                display = old_title
    if rule.key == "final_table_2026":
        display = ", ".join(rule.aliases)
    elif rule.key == "the_husband_2026":
        display = rule.display
    if rule.aliases == MAXTON_TITLES and norm(display) in MAXTON_KEYS:
        display = ", ".join(MAXTON_TITLES)
    year_suffix = ""
    if year is not None and not re.search(rf"(?<!\d){year}$", display):
        year_suffix = f" {year}"
    language_suffix = ""
    if old and rule.root == EASTERN_STAGING and rule.key == "generic_live_action_episode":
        label = re.search(r" (KOREAN|JAPANESE|CHINESE|HINDI)(?= \[[-\d])", old.name)
        if label:
            language_suffix = label[0]
    marker = format_episode_marker(all_eps, watch_state=watch_state, total=total)
    target = target_root / f"{display} S{rule.season:02d}{year_suffix}{language_suffix} {marker}{suffix}"
    if old and not merge_sources and old != target and defer_marker(
        old, target,
        pending_saves=pending_saves,
        verified_total=rule.total,
        nested_episode=rule.episode if (
            western_complete and source is not None and source.parent.parent == old
            and not additional_episodes
        ) else None,
    ):
        print(f"DEFER_MARKER {old} => {target}", file=sys.stderr, flush=True)
        target = old
    if (
        old is not None
        and not merge_sources
        and target_root == old.parent
        and all_eps == existing_eps
    ):
        existing_total, existing_watch_state, existing_suffix = folder_marker_metadata(old.name)
        if (
            existing_total == total
            and existing_watch_state == watch_state
            and existing_suffix == suffix
            and parse_marker(old.name) == all_eps
        ):
            target = old
    rename_from, merge_sources = choose_existing_season_target(target, matches, old)
    legacy_western = rule.key == "the_husband_2026" and old is not None and old.parent in {
        WESTERN_FINAL.parent / "_ws2sort", WESTERN_FINAL.parent / "_w2sort",
    }
    if legacy_western:
        merge_sources = list(dict.fromkeys([*merge_sources, old]))
        rename_from = None
    return target, target, rename_from, existing_eps, merge_sources


def qbt_paths(info: dict[str, Any]) -> list[Path]:
    content = str(info.get("content_path") or "")
    if not content:
        return []
    return iter_videos(Path(content))


def planned_destination(
    client: QbtClient,
    info: dict[str, Any],
    rule: Rule,
    destination_dir: Path,
    destination: Path,
    source: Path,
) -> Path:
    if rule.kind == "anime_batch" or (
        rule.kind in {"anime_episode", "live_action_episode"}
        and len(qbt_video_entries(client, info)) > 1
    ):
        manifest = qbt_batch_manifest(client, info, destination_dir)
        matches = [item for item in manifest if Path(str(item["source"])) == source]
        if len(matches) != 1:
            raise ValueError(f"could not map one qB batch member to the source: {source}")
        return Path(str(matches[0]["destination"]))
    if rule.kind not in {
        "anime_movie_existing", "western_movie_existing", "eastern_movie_existing",
    }:
        return destination / source.name
    matches = [
        item
        for item in client.files(str(info.get("hash") or ""))
        if Path(str(item.get("name") or "")).name == source.name
        and int(item.get("size") or -1) == source.stat().st_size
    ]
    if len(matches) != 1:
        raise ValueError(f"could not map one qB file member to the existing movie: {source}")
    relative = Path(str(matches[0].get("name") or ""))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"unsafe qB file member path: {relative}")
    return destination_dir / relative


def qbt_auxiliary_cleanup(
    info: dict[str, Any], client: QbtClient, *, nested_video: Path | None = None,
) -> list[Path]:
    save_path = Path(str(info.get("save_path") or ""))
    if not save_path.is_dir():
        return []
    members = client.files(str(info.get("hash") or ""))
    candidates: list[Path] = []
    subtitle_hashes: set[str] = set()
    reviewed = json.loads(os.getenv("QBT_REVIEWED_RELEASE_EXTRAS", "[]"))
    wrapper = Path(str(info.get("content_path") or ""))
    if not (isinstance(reviewed, list) and nested_video and nested_video.parent == wrapper
            and wrapper.parent == save_path and not wrapper.is_symlink()):
        reviewed = []
    for member in members:
        relative = Path(str(member.get("name") or ""))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        path = save_path / relative
        if not path.is_file() or path.stat().st_size != int(member.get("size") or -1):
            continue
        lower = path.name.casefold()
        suffix = path.suffix.casefold()
        if nested_video and str(path) in reviewed and not path.is_symlink():
            if path.parent == wrapper and lower in {
                nested_video.name.casefold() + ".nfo", nested_video.stem.casefold() + ".nfo",
            } and path.stat().st_size <= 65536:
                candidates.append(path)
                continue
            if (path.parent == wrapper / "Screens" and not path.parent.is_symlink()
                    and re.fullmatch(r"screen[0-9]{4}\.png", lower)):
                candidates.append(path)
                continue
        if suffix == ".txt" and path.stat().st_size < 1024:
            candidates.append(path)
            continue
        if suffix in {".jpg", ".jpeg", ".png"} and any(token in lower for token in ("yify", "yts", "rarbg")):
            candidates.append(path)
            continue
        if suffix not in {".srt", ".ass", ".ssa"}:
            continue
        if any(token in lower for token in ("french", ".fre.", ".fra.")):
            candidates.append(path)
            continue
        digest = sha256_file(path)
        if digest in subtitle_hashes:
            candidates.append(path)
        else:
            subtitle_hashes.add(digest)
    return candidates


def row_base(info: dict[str, Any], source: Path | None) -> dict[str, str]:
    source_size = source.stat().st_size if source and source.exists() else 0
    return {
        "action": "review",
        "status": "review",
        "hash": clean_text(info.get("hash")),
        "qbt_name": clean_text(info.get("name")),
        "source": str(source) if source else clean_text(info.get("content_path") or info.get("save_path")),
        "source_size": str(source_size),
        "destination_dir": "",
        "destination": "",
        "rename_from": "",
        "merge_sources": "",
        "merge_plan": "",
        "merge_count": "0",
        "merge_bytes": "0",
        "delete_files": "false",
        "cleanup_path": "",
        "cleanup_size": "",
        "cleanup_extras": "[]",
        "batch_members": "[]",
        "batch_keeper_plan": "[]",
        "batch_existing_episodes": "[]",
        "batch_cleanup_dirs": "[]",
        "group": group_of(clean_text(info.get("name"))),
        "reason": "",
    }


def coalesce_new_episode_destinations(
    planned: list[tuple[dict[str, str], Rule, Path]],
    managed_paths: list[Path] | None = None,
    pending_saves=(),
) -> None:
    groups: dict[
        tuple[str, str, str, int, int | None, int | None],
        list[tuple[dict[str, str], Rule, Path]],
    ] = {}
    for row, rule, source in planned:
        if (
            row.get("status") != "apply"
            or row.get("action") != "move_remove_qbt"
            or rule.kind not in {"anime_episode", "live_action_episode"}
            or rule.season is None
            or rule.episode is None
        ):
            continue
        identity = (
            rule.kind,
            str(rule.root),
            ",".join(sorted({norm(alias) for alias in rule.aliases if norm(alias)})),
            rule.season,
            rule.year,
            rule.total,
        )
        groups.setdefault(identity, []).append((row, rule, source))

    for group in groups.values():
        episodes = [rule.episode for _, rule, _ in group]
        if len(group) < 2 or len(set(episodes)) != len(episodes):
            continue
        merge_signatures = {
            (row.get("rename_from") or "", row.get("merge_sources") or "")
            for row, _, _ in group
        }
        if len(merge_signatures) != 1:
            for row, _, _ in group:
                row["status"] = "review"
                row["reason"] = (
                    "review required: same-season qB episodes resolve to different existing-folder merge plans"
                )
            continue

        _, first_rule, first_source = group[0]
        additional = set(episodes) - {first_rule.episode}
        try:
            target, _, _, _, _ = destination_for(
                first_rule, first_source, additional_episodes=additional, pending_saves=pending_saves,
            )
        except ValueError as exc:
            for row, _, _ in group:
                row["status"] = "review"
                row["reason"] = f"review required: {exc}"
            continue

        rename_from_text, merge_sources_text = next(iter(merge_signatures))
        merge_sources = list(dict.fromkeys(filter(None, merge_sources_text.split(";"))))
        merge_plan: list[str] = []
        merge_count = 0
        merge_bytes = 0
        merge_losers: list[Path] = []
        if merge_sources:
            merge_plan, conflicts, merge_count, merge_bytes, merge_losers = build_merge_plan(
                [Path(item) for item in merge_sources],
                target,
                managed_paths or [],
                first_rule,
                Path(rename_from_text) if rename_from_text else target,
            )
            if conflicts:
                for row, _, _ in group:
                    row["status"] = "review"
                    row["reason"] = "review required: " + "; ".join(conflicts[:8])
                continue

        frozen_cleanup: dict[str, dict[str, Any]] = {}
        cleanup_conflict = False
        for row, _, _ in group:
            for entry in cleanup_entries(row.get("cleanup_extras", "[]")):
                path = str(entry["path"])
                previous = frozen_cleanup.get(path)
                if previous is not None and (
                    previous.get("size") != entry.get("size")
                    or previous.get("sha256") != entry.get("sha256")
                ):
                    cleanup_conflict = True
                    break
                frozen_cleanup[path] = entry
            if cleanup_conflict:
                break
        for path in merge_losers:
            entry = json.loads(cleanup_snapshot([path]))
            if not entry:
                cleanup_conflict = True
                break
            previous = frozen_cleanup.get(str(entry[0]["path"]))
            if previous is not None and (
                previous.get("size") != entry[0].get("size")
                or previous.get("sha256") != entry[0].get("sha256")
            ):
                cleanup_conflict = True
                break
            frozen_cleanup[str(entry[0]["path"])] = entry[0]
        if cleanup_conflict:
            for row, _, _ in group:
                row["status"] = "review"
                row["reason"] = "review required: grouped qB episodes have conflicting duplicate-cleanup snapshots"
            continue

        ordered_cleanup = [frozen_cleanup[path] for path in sorted(frozen_cleanup, key=str.casefold)]
        for index, (row, rule, source) in enumerate(group):
            row["destination_dir"] = str(target)
            row["destination"] = str(target / source.name)
            row["rename_from"] = rename_from_text if index == 0 else ""
            row["merge_sources"] = ";".join(merge_sources) if index == 0 else ""
            row["merge_plan"] = "|".join(merge_plan) if index == 0 else ""
            row["merge_count"] = str(merge_count if index == 0 else 0)
            row["merge_bytes"] = str(merge_bytes if index == 0 else 0)
            row["cleanup_extras"] = (
                json.dumps(ordered_cleanup, separators=(",", ":")) if index == 0 else "[]"
            )
            row["reason"] = (
                f"qB complete; grouped {len(group)} unique episodes for "
                f"{rule.display} S{rule.season:02d} into one season directory"
            )


FIELDS = [
    "action",
    "status",
    "hash",
    "qbt_name",
    "source",
    "source_size",
    "destination_dir",
    "destination",
    "rename_from",
    "merge_sources",
    "merge_plan",
    "merge_count",
    "merge_bytes",
    "delete_files",
    "cleanup_path",
    "cleanup_size",
    "cleanup_extras",
    "batch_members",
    "batch_keeper_plan",
    "batch_existing_episodes",
    "batch_cleanup_dirs",
    "group",
    "reason",
]
RESULT_FIELDS = FIELDS + ["result", "detail", "member_receipts", "removed_extras", "index_operations"]


def confirmed_rss_installer(client, info, path, size):
    tags = {tag.strip() for tag in (info.get("tags") or "").split(",")}
    if "rss-auto" not in tags or not suspicious_release(path, size):
        return False
    digest = info["hash"]
    return installer_matches(info, client.files(digest), digest, path, size, path)


def preserve_reviewed_edition(rows: list[dict[str, str]], selected: str | None, older: Path) -> None:
    """Narrow one reviewed append to a recording-only detach, never a merge or replacement."""
    if len(rows) != 1 or not re.fullmatch("[a-f0-9]{40}", selected or ""):
        raise ValueError("preserving an edition requires one selected hash")
    row = rows[0]
    destination = Path(row.get("destination", ""))
    if (row.get("hash") != selected or row.get("status") != "apply"
            or row.get("action") != "move_remove_qbt" or row.get("delete_files") != "false"
            or any(row.get(key) for key in ("rename_from", "merge_sources", "merge_plan", "cleanup_path"))
            or row.get("batch_members", "[]") != "[]"
            or not older.is_absolute() or older == destination or older.parent != destination.parent
            or str(older.parent) != row.get("destination_dir")
            or [e["path"] for e in cleanup_entries(row.get("cleanup_extras", "[]"))] != [str(older)]):
        raise ValueError("expected an append with exactly the reviewed sibling as cleanup target")
    row["cleanup_extras"] = "[]"
    row["reason"] = f"preserve distinct edition pending comparison: {older.name}"


def review_holds() -> dict[str, str]:
    """Use the same local decisions for normal, streamed and isolated plans."""
    try:
        holds = json.loads(QBT_HOLDS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(holds, dict) or any(
        not re.fullmatch(r"[0-9a-f]{40}", key) or not isinstance(reason, str) or not reason.strip()
        for key, reason in holds.items()
    ):
        raise ValueError("invalid qB review holds; expected full lowercase hashes and reasons")
    return holds


def verified_library_duplicate(rule: Rule, source: Path, managed: list[Path], pending: set[Path]) -> Path | None:
    """Resolve a feed duplicate directly, not via a disposable qB sibling."""
    if (rule.kind != "anime_episode" or rule.season is None or rule.episode is None
            or group_of(source.name) not in {"ToonHub", "MeGusta"} or mixed_story_order(rule)):
        return None
    folder, _, rename_from, _, merges = destination_for(rule, source, pending_saves=pending)
    if rename_from or merges or folder == source.parent or folder.is_symlink():
        return None
    matches = episode_files(folder, rule.season, rule.episode, rule.aliases,
                            auxiliary_scope=episode_auxiliary_scope(source.name, source.parent.name))
    if len(matches) != 1:
        return None
    keeper = matches[0]
    if (keeper.parent != folder or keeper.is_symlink() or group_of(keeper.name) not in NON_JUDAS_PREFERRED
            or norm(display_title(keeper.name)) not in episode_rule_title_keys(rule)
            or release_edition_status(f"{keeper.name} {folder.name}") !=
            release_edition_status(f"{source.name} {source.parent.name}")
            or keeper.stat().st_size >= source.stat().st_size
            or any(path == keeper or path in keeper.parents for path in managed)):
        return None
    try:
        receipt = inspect_cached_receipt(keeper)
    except (ValueError, OSError, sqlite3.Error):
        return None
    if receipt.get("full_decode") == "pass" and receipt.get("english_subtitle_streams"):
        return keeper
    return None


def moving_episode_key(info: dict[str, Any]) -> tuple[str, int, int] | None:
    name = str(info.get("name") or "")
    match = re.search(r"(?i)\bs(\d{1,3})e(\d{1,4})(?!\d)", name)
    if match and (title := norm(name[:match.start()])):
        return title, int(match[1]), int(match[2])
    return None


def build_plan(
    client: QbtClient,
    infos_override: Iterable[dict[str, Any]] | None = None,
    managed_paths_by_hash_override: dict[str, list[Path]] | None = None,
    source_by_hash_override: dict[str, Path | None] | None = None,
    library_index_ready: bool = False,
    reset_file_cache: bool = True,
    plan_hashes: str | None = None,
    pending_saves: set[Path] | None = None,
) -> list[dict[str, str]]:
    plan_started = time.perf_counter()
    rows: list[dict[str, str]] = []
    planned_episode_rows: list[tuple[dict[str, str], Rule, Path]] = []
    reset_cache = getattr(client, "reset_file_cache", None)
    if reset_file_cache and callable(reset_cache):
        reset_cache()
    stage_started = time.perf_counter()
    infos = list(infos_override) if infos_override is not None else client.info()
    if pending_saves is None:
        pending_saves = pending_save_dirs(infos)
    print(
        f"SORT_PLAN_TIMING stage=qbt_info seconds={time.perf_counter() - stage_started:.3f} "
        f"torrents={len(infos)}",
        flush=True,
    )
    complete_infos = [info for info in infos if complete(info)]
    # Narrow routing only. Retain all infos for the managed-path safety checks.
    if plan_hashes is not None:
        requested = [h.strip().lower() for h in plan_hashes.split(",")]
        if len(set(requested)) != len(requested) or not all(re.fullmatch("[a-f0-9]{40}", h) for h in requested):
            raise ValueError("Expected distinct full torrent hashes")
        complete_infos = [info for info in complete_infos if str(info.get("hash")).lower() in requested]
        if sorted(str(info["hash"]).lower() for info in complete_infos) != sorted(requested):
            raise ValueError("Selected torrents missing, ambiguous or incomplete")
    # qB reports 100% while relocating a finished payload from temporary
    # storage. Don't promote its larger sibling before both paths settle.
    moving = [info for info in infos if info.get("state") == "moving"]
    moving_keys = {key for info in moving if (key := moving_episode_key(info))}
    holds = review_holds()
    if holds:
        # Leave infos intact: the held torrent still owns its paths.
        available = []
        for info in complete_infos:
            key = str(info.get("hash") or "").lower()
            if key not in holds:
                available.append(info)
                continue
            row = row_base(info, None)
            row.update(reason="review required: " + holds[key], source_size=str(info.get("size") or 0))
            rows.append(row)
        complete_infos = available
        if not complete_infos:
            return rows
    if moving:
        available = []
        for info in complete_infos:
            if (not is_hnime_scope(info) and (
                    info.get("state") == "moving" or moving_episode_key(info) in moving_keys)):
                row = row_base(info, None)
                row.update(reason="qB still moving this payload or episode sibling; retry after relocation",
                           source_size=str(info.get("size") or 0))
                rows.append(row)
            else:
                available.append(info)
        complete_infos = available
        if not complete_infos:
            return rows
    stage_started = time.perf_counter()
    source_by_hash: dict[str, Path | None] = (
        source_by_hash_override
        if source_by_hash_override is not None
        else {}
    )
    if source_by_hash_override is None:
        for info in complete_infos:
            if is_hnime_scope(info):
                continue
            source_by_hash[str(info.get("hash") or "").lower()] = source_for(client, info)
    source_prefetch_seconds = time.perf_counter() - stage_started
    index_infos = [info for info in complete_infos if not is_hnime_scope(info)]
    title_hints = library_title_hints(index_infos, source_by_hash)
    index_started = time.perf_counter()
    if not library_index_ready:
        if title_hints:
            load_library_index(index_infos, title_hints)
        else:
            reset_library_index()
    print(
        f"SORT_PLAN_TIMING stage=source_prefetch seconds={source_prefetch_seconds:.3f} "
        f"completed={len(complete_infos)}",
        flush=True,
    )
    print(
        f"SORT_PLAN_TIMING stage=library_index seconds={time.perf_counter() - index_started:.3f} "
        f"title_hints={len(title_hints)}",
        flush=True,
    )
    existing_season_folders.cache_clear()
    fallback_title_candidates.cache_clear()
    stage_started = time.perf_counter()
    managed_paths_by_hash = managed_paths_by_hash_override
    if managed_paths_by_hash is None:
        if plan_hashes is not None:
            managed_paths_by_hash = selected_plan_owners(infos, complete_infos, source_by_hash, client)
        else:
            managed_paths_by_hash = qbt_paths_by_hash(infos, client)
    managed_paths = [path for paths in managed_paths_by_hash.values() for path in paths]
    print(
        f"SORT_PLAN_TIMING stage=qbt_managed_paths seconds={time.perf_counter() - stage_started:.3f} "
        f"paths={len(managed_paths)}",
        flush=True,
    )
    stage_started = time.perf_counter()
    duplicate_candidates = [
        (info, source)
        for info in complete_infos
        for source in [source_by_hash.get(str(info.get("hash") or "").lower())]
        if source is not None and source.is_file() and not is_hnime_scope(info, source)
    ]
    # Reuse classifications only within this snapshot, never during apply.
    resolved_rules: dict[tuple[str, Path], Rule | None] = {}
    duplicate_losers = qbt_episode_duplicate_losers(
        duplicate_candidates, client, resolved_rules=resolved_rules
    )
    print(
        f"SORT_PLAN_TIMING stage=duplicate_scan seconds={time.perf_counter() - stage_started:.3f} "
        f"candidates={len(duplicate_candidates)} losers={len(duplicate_losers)}",
        flush=True,
    )
    stage_started = time.perf_counter()
    for info in sorted(complete_infos, key=lambda item: str(item.get("name") or "").lower()):
        source = source_by_hash.get(str(info.get("hash") or "").lower())
        row = row_base(info, source)
        row_hash = str(info.get("hash") or "").lower()
        if is_hnime_scope(info, source):
            row["reason"] = "Hnime content is reserved for the dedicated _hnime workflow"
            rows.append(row)
            continue
        row_managed_paths = [
            path
            for torrent_hash, paths in managed_paths_by_hash.items()
            if torrent_hash != row_hash
            for path in paths
        ]
        archive = Path(info.get("content_path") or "")
        if source is None and archive.suffix.lower() == ".zip":
            row["reason"] = "suspicious ZIP instead of video; metadata only, verify origin"
            size = int(info.get("size") or 0)
            if (archive not in row_managed_paths and archive.is_file()
                    and confirmed_rss_installer(client, info, archive, size)):
                row.update(status="apply", action="delete_rss_installer", delete_files="true",
                           source_size=str(size), reason="automatic RSS suspicious ZIP signature")
            rows.append(row)
            continue
        if source is None or not source.exists():
            row["reason"] = "qB reports complete but local single video content was not resolved"
            rows.append(row)
            continue
        if source.name.endswith(".!qB") or source.name.endswith(".qb!"):
            row["reason"] = "unfinished qB partial content is never eligible"
            rows.append(row)
            continue
        try:
            key = (row_hash, source)
            rule = resolved_rules[key] if key in resolved_rules else rule_for(client, info, source)
            if (source.parent.name == "Specials" and source.parent.parent.parent == ANIME_STAGING
                    and source.name.startswith("[DiabloTripleA] Ladies versus Butlers! - S00SP")):
                target = ANIME_FINAL / LADIES_SPECIALS
                manifest = qbt_batch_manifest(client, info, target)
                if (not reviewed_specials_wrapper(manifest, target)
                        or any(path_under(p, source.parent.parent) or path_under(p, target)
                               for p in row_managed_paths)):
                    raise ValueError("Specials selection or ownership needs review")
                for member in manifest:
                    member["flat_destination"] = str(target / Path(member["name"]).name)
                row.update(action="move_remove_qbt", status="apply", destination_dir=str(target),
                           destination=str(target / source.name), batch_members=json.dumps(manifest),
                           reason="Selected S00SP01-06 only; keep separate from main season")
                rows.append(row)
                continue
            if rule is None:
                row["reason"] = "completed torrent title is outside the current safe routing map"
                rows.append(row)
                continue
            rule = expand_manual_rule_aliases(rule)
            # A recovery torrent's advertised range includes disabled episodes.
            # Moving the selection alone would split the shared staging season.
            if (rule.kind == "anime_batch" and source.parent.parent == ANIME_STAGING
                    and archive == source.parent == Path(info.get("save_path") or "")
                    and any(entry.get("priority", 1) == 0
                            and Path(entry["name"]).suffix.lower() in VIDEO_EXTENSIONS
                            for entry in client.files(row_hash))):
                row["reason"] = "selective season recovery; verify via media-episode-recovery-detach-plan"
                rows.append(row)
                continue
            duplicate_keeper = duplicate_losers.get(row_hash)
            library_keeper = None
            if row_hash in duplicate_losers:
                library_keeper = verified_library_duplicate(rule, source, managed_paths, pending_saves)
                if library_keeper is not None:
                    duplicate_keeper = library_keeper
            if row_hash in duplicate_losers and duplicate_keeper is None:
                row["reason"] = "duplicate awaiting cached playback evidence; retain both copies"
                rows.append(row)
                continue
            if duplicate_keeper is not None:
                row["action"] = "delete_qbt_duplicate"
                row["status"] = "apply"
                row["delete_files"] = "true"
                row["cleanup_path"] = str(duplicate_keeper)
                row["cleanup_size"] = str(duplicate_keeper.stat().st_size)
                row["cleanup_extras"] = "[]"
                row["reason"] = "verified smaller English library copy" if library_keeper is not None else (
                    "same title, season, and episode as another completed qB torrent; "
                    "keeper selected by edition, preferred release group, and size after playability checks"
                )
                rows.append(row)
                continue
            episode_batch = rule.kind == "anime_batch"
            multi_video_episode = (
                not episode_batch
                and rule.kind in {"anime_episode", "live_action_episode"}
                and len(qbt_video_entries(client, info)) > 1
            )
            destination_dir, destination, rename_from, _, merge_sources = destination_for(
                rule, source, pending_saves=pending_saves if not episode_batch and not multi_video_episode else (),
            )
            if (
                multi_video_episode
            ):
                if mixed_story_order(rule):
                    raise ValueError("verify story identities before merging a mixed-order batch")
                provisional = qbt_batch_manifest(client, info, destination_dir)
                episode_values = [
                    episode_key_for_rule(Path(str(member["name"])), rule)
                    for member in provisional
                ]
                unknown_members = [
                    str(member["name"])
                    for member, episode in zip(provisional, episode_values)
                    if episode is None and not is_numbered_batch_extra(str(member["name"]))
                ]
                episodes = [episode for episode in episode_values if episode is not None]
                duplicate_episodes = sorted(
                    episode for episode in set(episodes) if episodes.count(episode) > 1
                )
                if unknown_members or not episodes or duplicate_episodes:
                    raise ValueError(
                        "multi-video qB torrent does not map to unique episodes in one season; "
                        f"unmatched={json.dumps(unknown_members, ensure_ascii=False)} "
                        f"duplicate_episodes={duplicate_episodes} rule={rule.key} "
                        f"season={rule.season} aliases={json.dumps(rule.aliases, ensure_ascii=False)}"
                    )
                episode_batch = True
                destination_dir, destination, rename_from, _, merge_sources = destination_for(
                    rule,
                    source,
                    additional_episodes={int(episode) for episode in episodes},
                )
            batch_source_wins = False
            mixed_wrapper_existing: dict[int, Path] = {}
            row["destination_dir"] = str(destination_dir)
            row["destination"] = str(
                planned_destination(client, info, rule, destination_dir, destination, source)
            )
            row["rename_from"] = str(rename_from) if rename_from else ""
            if rename_from and not episode_batch:
                merge_sources = list(dict.fromkeys([rename_from, *merge_sources]))
            movie_duplicate = plan_anime_movie_duplicate(
                rule, source, [destination_dir, *merge_sources], row_managed_paths,
            )
            if movie_duplicate is not None:
                winner, keeper, losers = movie_duplicate
                if winner == "existing" and keeper is not None:
                    row["action"] = "delete_qbt_duplicate"
                    row["status"] = "apply"
                    row["delete_files"] = "true"
                    row["cleanup_path"] = str(keeper)
                    row["cleanup_size"] = str(keeper.stat().st_size)
                    row["reason"] = (
                        f"same mapped anime movie; keep smaller verified existing copy {keeper.name} "
                        f"({keeper.stat().st_size} bytes)"
                    )
                    rows.append(row)
                    continue
                append_cleanup_snapshot(row, losers)
                if losers:
                    row["reason"] = (
                        "same mapped anime movie; keep the smaller/preferred qB copy and remove "
                        "the exact existing copy after verified move"
                    )
            if episode_batch:
                manifest = qbt_batch_manifest(client, info, destination_dir)
                for member in manifest:
                    member["episode"] = episode_key_for_rule(Path(str(member["name"])), rule)
                row["batch_members"] = json.dumps(manifest, separators=(",", ":"))
                if (
                    destination_dir == Path(str(info.get("save_path") or ""))
                    and all(
                        Path(str(member["source"])) == Path(str(member["destination"]))
                        for member in manifest
                    )
                ):
                    row["action"] = "move_remove_qbt"
                    row["status"] = "apply"
                    row["reason"] = (
                        "qB batch already resides in its matched season folder; verify every member, "
                        "then remove the qB record with deleteFiles=false"
                    )
                    append_directory_auxiliary_cleanup(row, [destination_dir])
                    rows.append(row)
                    continue
                # qB owns the source season directory; its native location change
                # must carry the complete nested torrent layout into the target.
                # A title-named torrent wrapper can match its own library alias,
                # including when an episode rule was expanded into a batch.
                wrapper = Path(manifest[0]["source"]).parent
                if wrapper == rename_from or wrapper in merge_sources:
                    members = batch_with_cover(client, info, manifest, destination_dir)
                    if not plain_batch_wrapper(members, destination_dir):
                        mixed_wrapper = reviewed_mixed_batch_wrapper(
                            info, manifest, rule, row_managed_paths,
                        )
                        if mixed_wrapper is None:
                            raise ValueError("source overlaps a season folder with unverified contents")
                        mixed_wrapper_existing, partfiles = mixed_wrapper
                        row["batch_existing_episodes"] = json.dumps(
                            sorted(mixed_wrapper_existing), separators=(",", ":"),
                        )
                        if partfiles:
                            append_cleanup_snapshot(row, partfiles)
                    else:
                        if wrapper == rename_from:
                            rename_from = None
                            row["rename_from"] = ""
                        merge_sources = [path for path in merge_sources if path != wrapper]
                if rule.kind == "anime_batch":
                    row["rename_from"] = ""
                if rename_from or merge_sources or destination_dir.is_dir():
                    existing_dirs = list(dict.fromkeys(
                        path for path in (destination_dir, rename_from, *merge_sources)
                        if path is not None and path.is_dir()
                    ))
                    row["merge_sources"] = ";".join(
                        str(path) for path in existing_dirs if path != destination_dir
                    )
                    append_directory_auxiliary_cleanup(row, existing_dirs)
                    if os.getenv("QBT_REMUX_HASH") == row["hash"] and os.getenv("QBT_PLAN_HASHES") == row["hash"]:
                        if (destination_dir.parent != ANIME_FINAL or existing_dirs != [destination_dir]
                                or rename_from or merge_sources or json.loads(row["cleanup_extras"])
                                or not STATE_DIR.name.startswith("selected-")):
                            raise ValueError("remux requires an isolated, existing final season")
                        keepers = remux_keepers(manifest, destination_dir)
                        row.update(action="delete_qbt_duplicate", status="apply", delete_files="true",
                                   batch_keeper_plan=json.dumps(keepers, separators=(",", ":")),
                                   reason="Same-name remux candidates; mandatory QBT_BATCH_REVIEW before apply")
                        rows.append(row)
                        continue
                    if rule.key == "robot_girls_z_s01_grouped_batch":
                        legacy_roots = [
                            path for path in existing_dirs
                            if path.parent == ANIME_STAGING
                            and norm(path.name).startswith("robotgirlsz")
                        ]
                        content = Path(str(info.get("content_path") or ""))
                        old_batch = (
                            robot_girls_z_existing_batch_file(
                                legacy_roots[0], content, row["hash"],
                            )
                            if len(legacy_roots) == 1
                            else None
                        )
                        qbt_keepers = plan_qbt_batch_keepers(
                            manifest, rule, [], row_managed_paths, destination_dir,
                        )
                        if (
                            old_batch is None
                            or qbt_keepers is None
                            or (destination_dir / old_batch.name).exists()
                        ):
                            row["reason"] = (
                                "review required: Robot Girls Z grouped batch or existing 01-03 keeper changed"
                            )
                            rows.append(row)
                            continue
                        keepers, _existing_losers, qbt_losers = qbt_keepers
                        if qbt_losers:
                            row["reason"] = (
                                "review required: Robot Girls Z grouped batch has a duplicate keeper conflict"
                            )
                            rows.append(row)
                            continue
                        keepers.append({
                            "episode": 1,
                            "origin": "existing",
                            "name": old_batch.name,
                            "path": str(old_batch),
                            "destination": str(destination_dir / old_batch.name),
                            "size": old_batch.stat().st_size,
                            "group": group_of(old_batch.name),
                            "sha256": planned_keeper_digest(old_batch),
                        })
                        keepers.sort(key=lambda item: int(item["episode"]))
                        partfiles = [
                            legacy_roots[0] / f"{prefix}{row['hash']}.parts"
                            for prefix in ("", ".")
                            if (legacy_roots[0] / f"{prefix}{row['hash']}.parts").is_file()
                        ]
                        if len(partfiles) > 1 or any(path.is_symlink() for path in partfiles):
                            row["reason"] = "review required: unexpected or duplicate Robot Girls Z qB partfile"
                            rows.append(row)
                            continue
                        if partfiles:
                            partfile = partfiles[0]
                            append_cleanup_snapshot(row, [partfile])
                        row["action"] = "merge_qbt_batch"
                        row["status"] = "apply"
                        row["batch_existing_episodes"] = "[1]"
                        row["batch_keeper_plan"] = json.dumps(keepers, separators=(",", ":"))
                        row["batch_cleanup_dirs"] = json.dumps(
                            batch_empty_directory_plan(legacy_roots, [old_batch]),
                            separators=(",", ":"),
                        )
                        row["reason"] = (
                            "exact Robot Girls Z 01-03/04-06/07-09 spans verified; retain the existing "
                            "01-03 batch, move selected 04-09 through qB, then remove only the exact "
                            "hash-named qB partfile"
                        )
                        rows.append(row)
                        continue
                    batch_keeper_plan = plan_qbt_batch_duplicate_keepers(
                        manifest,
                        rule,
                        existing_dirs,
                        row_managed_paths,
                    )
                    if batch_keeper_plan is not None:
                        keepers, losers = batch_keeper_plan
                        loser_paths = [Path(path) for path in losers]
                        keepers_in_target = destination_dir.is_dir() and all(
                            path_under(Path(item["path"]), destination_dir) for item in keepers
                        )
                        keepers_in_rename_source = (
                            rename_from is not None
                            and rename_from.is_dir()
                            and not destination_dir.exists()
                            and all(path_under(Path(item["path"]), rename_from) for item in keepers)
                        )
                        if keepers_in_target or keepers_in_rename_source:
                            row["action"] = "delete_qbt_duplicate"
                            row["status"] = "apply"
                            row["delete_files"] = "true"
                            row["batch_keeper_plan"] = json.dumps(keepers, separators=(",", ":"))
                            row["cleanup_extras"] = cleanup_snapshot(loser_paths, preview=True)
                            row["batch_cleanup_dirs"] = json.dumps(
                                batch_empty_directory_plan(merge_sources, loser_paths),
                                separators=(",", ":"),
                            )
                            row["rename_from"] = str(rename_from) if keepers_in_rename_source else ""
                            row["reason"] = (
                                f"all {len(manifest)} qB batch episodes lose to smaller preferred existing copies; "
                                "delete the batch and exact frozen duplicate files"
                            )
                            rows.append(row)
                            continue
                    batch_source_losers = (
                        None if mixed_wrapper_existing else plan_qbt_batch_source_wins(
                            manifest, rule, existing_dirs, row_managed_paths,
                        )
                    )
                    if batch_source_losers is not None:
                        row["merge_sources"] = ";".join(
                            str(path) for path in existing_dirs if path != destination_dir
                        )
                        merge_cleanup_snapshots(row, [cleanup_snapshot(batch_source_losers, preview=True)])
                        row["batch_cleanup_dirs"] = json.dumps(
                            batch_empty_directory_plan(
                                [path for path in existing_dirs if path != destination_dir],
                                batch_source_losers,
                            ),
                            separators=(",", ":"),
                        )
                        batch_source_wins = True
                        row["reason"] = (
                            f"qB batch is the preferred/smaller keeper for all {len(manifest)} episodes; "
                            f"move natively and remove {len(batch_source_losers)} exact older copies"
                        )
                    else:
                        selection = plan_qbt_batch_keepers(
                            manifest, rule, existing_dirs, row_managed_paths, destination_dir,
                            existing_only=mixed_wrapper_existing,
                        )
                        if selection is None:
                            row["reason"] = (
                                "review required: batch duplicates do not have one unambiguous "
                                "preferred/smaller keeper per episode"
                            )
                            rows.append(row)
                            continue
                        keepers, existing_losers, _qbt_losers = selection
                        origins = {str(item["origin"]) for item in keepers}
                        if not origins.issubset({"qbt", "existing"}) or "qbt" not in origins:
                            row["reason"] = (
                                "review required: batch keeper selection has no qB episode winner"
                            )
                            rows.append(row)
                            continue
                        row["action"] = "merge_qbt_batch"
                        row["status"] = "apply"
                        row["batch_keeper_plan"] = json.dumps(keepers, separators=(",", ":"))
                        row["merge_sources"] = ";".join(
                            str(path) for path in existing_dirs if path != destination_dir
                        )
                        merge_cleanup_snapshots(row, [cleanup_snapshot(existing_losers, preview=True)])
                        files_leaving_existing = [
                            *existing_losers,
                            *(Path(str(item["path"])) for item in keepers if item["origin"] == "existing"),
                            *(Path(str(item["source"])) for item in manifest),
                        ]
                        row["batch_cleanup_dirs"] = json.dumps(
                            batch_empty_directory_plan(
                                [path for path in existing_dirs if path != destination_dir],
                                files_leaving_existing,
                            ),
                            separators=(",", ":"),
                        )
                        batch_source_wins = True
                        row["reason"] = (
                            f"batch winners: {sum(item['origin'] == 'qbt' for item in keepers)} qB and "
                            f"{sum(item['origin'] == 'existing' for item in keepers)} existing per-episode keepers; "
                            "move via qB, then consolidate and remove exact verified duplicates"
                        )
            if merge_sources and not batch_source_wins and not episode_batch:
                merge_items, conflicts, merge_count, merge_bytes, merge_losers = build_merge_plan(
                    merge_sources, destination_dir, row_managed_paths, rule,
                    destination_dir if episode_batch else rename_from or destination_dir,
                )
                row["merge_sources"] = ";".join(str(path) for path in merge_sources)
                row["merge_plan"] = "|".join(merge_items)
                row["merge_count"] = str(merge_count)
                row["merge_bytes"] = str(merge_bytes)
                if conflicts:
                    row["reason"] = "review required: " + "; ".join(conflicts[:8])
                    rows.append(row)
                    continue
                if (
                    not episode_batch
                    and rename_from
                    and any(path_under(managed, rename_from) for managed in row_managed_paths)
                ):
                    row["reason"] = "review required: qB manages the selected primary directory"
                    rows.append(row)
                    continue
                append_cleanup_snapshot(row, merge_losers)

            if (
                not episode_batch
                and rule.kind in {"anime_episode", "live_action_episode"}
                and rule.season is not None
                and rule.episode is not None
            ):
                existing = [
                    path
                    for path in episode_files(
                        rename_from or destination_dir, rule.season, rule.episode,
                        rule.aliases,
                        auxiliary_scope=episode_auxiliary_scope(source.name, source.parent.name),
                    )
                    if path != source
                ]
                if mixed_story_order(rule):
                    existing = [path for path in existing if same_story_release(source, path)]
                source_group = group_of(source.name)
                winner, winner_path, losers = choose_episode_keeper(
                    source_group,
                    source.stat().st_size,
                    existing,
                    source.name,
                    source_path=source,
                    judas_expanded_title=judas_has_expanded_title(
                        f"{info.get('name') or ''} {source.name}", rule.aliases,
                    ),
                    strict_uncensored=requires_uncensored_edition(rule.aliases),
                )
                managed_losers = [path for path in losers if path in managed_paths]
                cleanup_extras = [path for path in losers if path not in managed_paths]
                if winner == "review":
                    row["reason"] = (
                        "review required: uncensored edition is preferred, but this source's cut is unknown"
                    )
                    rows.append(row)
                    continue
                if existing and winner == "existing":
                    if len(qbt_video_entries(client, info)) > 1:
                        row["reason"] = (
                            "review required: multi-video qB torrent has a duplicate episode; "
                            "do not delete the whole batch as a single-episode duplicate"
                        )
                        rows.append(row)
                        continue
                    row["action"] = "delete_qbt_duplicate"
                    row["status"] = "apply"
                    row["delete_files"] = "true"
                    row["cleanup_path"] = str(winner_path)
                    row["cleanup_size"] = str(winner_path.stat().st_size)
                    row["cleanup_extras"] = cleanup_snapshot(cleanup_extras)
                    # A single existing season needs no relocation to discard a redundant feed item.
                    if (source_group in PREFERRED_GROUPS | {"ToonHub", "MeGusta"} and rename_from
                            and merge_sources == [rename_from] and winner_path.parent == rename_from
                            and group_of(winner_path.name) in PREFERRED_GROUPS and not losers
                            and winner_path.stat().st_size < source.stat().st_size
                            and english_subtitle_status(winner_path) is True):
                        row["destination_dir"] = str(rename_from)
                        row["destination"] = str(winner_path)
                        row["rename_from"] = row["merge_sources"] = row["merge_plan"] = ""
                        row["merge_count"] = row["merge_bytes"] = "0"
                    elif not rename_from and not merge_sources:
                        row["rename_from"] = ""
                        row["merge_sources"] = ""
                        row["merge_plan"] = ""
                        row["merge_count"] = "0"
                        row["merge_bytes"] = "0"
                    row["reason"] = f"duplicate loses to {winner_path.name}; remove larger/nonpreferred copies"
                    if managed_losers:
                        row["reason"] += "; other qB-managed duplicate(s) remain separately tracked"
                    rows.append(row)
                    continue
                if winner == "source" and losers:
                    append_cleanup_snapshot(row, cleanup_extras)
                    if cleanup_extras:
                        row["reason"] = f"keep {source_group} by release preference/size; remove older duplicate(s) after verified move"
                    if managed_losers:
                        row["reason"] += "; qB-managed duplicate(s) remain separately tracked"

            if episode_batch:
                collisions = [
                    str(item["destination"])
                    for item in json.loads(row["batch_members"])
                    if Path(str(item["destination"])).exists()
                ]
                if collisions:
                    collision_set = set(collisions)
                    keeper_by_episode = {
                        int(item["episode"]): item
                        for item in json.loads(row.get("batch_keeper_plan") or "[]")
                    }
                    collision_members = [
                        item for item in json.loads(row["batch_members"])
                        if str(item["destination"]) in collision_set
                    ]
                    safe_collisions = bool(collision_members) and all(
                        item.get("episode") is not None
                        and int(item["episode"]) in keeper_by_episode
                        and keeper_by_episode[int(item["episode"])].get("origin") == "existing"
                        and Path(str(keeper_by_episode[int(item["episode"])].get("destination") or ""))
                        == Path(str(item["destination"]))
                        and Path(str(item["destination"])).is_file()
                        for item in collision_members
                    )
                    if safe_collisions:
                        row["reason"] = (
                            "batch has same-name qB losers for verified existing keepers; "
                            "the apply stage will rename those qB members before moving"
                        )
                    else:
                        row["status"] = "review"
                        row["action"] = "review"
                        row["reason"] = "review required: batch destination already contains member(s): " + ", ".join(collisions[:8])
                        rows.append(row)
                        continue
            elif destination.exists() and destination != source.parent:
                existing_destination = destination / source.name
                if existing_destination.exists() and existing_destination != source:
                    entries = qbt_video_entries(client, info)
                    if len(entries) == 1 and same_file(source, existing_destination):
                        row["action"] = "delete_qbt_duplicate"
                        row["status"] = "apply"
                        row["delete_files"] = "true"
                        row["cleanup_path"] = str(existing_destination)
                        row["cleanup_size"] = str(existing_destination.stat().st_size)
                        row["reason"] = "exact byte-identical single-file collision at canonical destination"
                        rows.append(row)
                        continue
                    if len(entries) > 1:
                        collision_safe = True
                        missing_members = 0
                        conflicting_members = 0
                        for entry in entries:
                            member_name = Path(str(entry.get("name") or "")).name
                            member_destination = destination / member_name
                            if not member_destination.exists():
                                missing_members += 1
                                continue
                            try:
                                if member_destination.stat().st_size != int(entry.get("size") or -1):
                                    conflicting_members += 1
                                    collision_safe = False
                            except OSError:
                                collision_safe = False
                                conflicting_members += 1
                        if collision_safe:
                            row["action"] = "merge_qbt_collision" if missing_members else "delete_qbt_duplicate"
                            row["status"] = "apply"
                            row["delete_files"] = "false" if missing_members else "true"
                            row["reason"] = (
                                f"qB batch collision; merge {missing_members} missing member(s) after qB-native staging"
                                if missing_members
                                else "qB batch is an exact size-matched duplicate of the canonical folder"
                            )
                            rows.append(row)
                            continue
                        if missing_members == 0:
                            row["action"] = "delete_qbt_duplicate"
                            row["status"] = "apply"
                            row["delete_files"] = "true"
                            row["reason"] = (
                                f"qB batch duplicate; canonical folder already contains all {len(entries)} members "
                                f"({conflicting_members} size difference(s)); keep canonical files"
                            )
                            rows.append(row)
                            continue
                    row["reason"] = "destination filename already exists; review collision"
                    rows.append(row)
                    continue
            if row.get("status") != "apply":
                row["action"] = "move_remove_qbt"
                row["status"] = "apply"
            if row.get("action") == "move_remove_qbt":
                auxiliary_dirs = [
                    path for path in (destination_dir, rename_from, *merge_sources)
                    if path is not None and path.is_dir()
                ]
                append_directory_auxiliary_cleanup(row, auxiliary_dirs)
                flat_members = (batch_with_cover(client, info, manifest, destination_dir)
                                if episode_batch and rule.kind in {"anime_batch", "anime_episode"} and not auxiliary_dirs else [])
                if plain_batch_wrapper(flat_members, destination_dir):
                    for member in flat_members:
                        member["flat_destination"] = str(destination_dir / Path(member["name"]).name)
                    row["destination"] = str(destination_dir / source.name)
                    row["batch_members"] = json.dumps(flat_members, separators=(",", ":"))
                    row["reason"] = "qB batch move, detach and flatten the reviewed release folder"
            if rule.kind in {
                "anime_movie_existing", "western_movie_existing", "eastern_movie_existing",
                "eastern_movie",
            }:
                row["cleanup_extras"] = cleanup_snapshot(qbt_auxiliary_cleanup(info, client))
            elif (
                row["action"] == "move_remove_qbt"
                and not episode_batch
                and not multi_video_episode
                and destination_dir == Path(str(info.get("save_path") or ""))
                and source.parent != destination_dir
            ):
                row["cleanup_extras"] = cleanup_snapshot(qbt_auxiliary_cleanup(info, client, nested_video=source))
            if row["merge_count"] != "0":
                row["reason"] = row["reason"] or f"qB complete; consolidate {row['merge_count']} files from duplicate season directories"
            else:
                row["reason"] = row["reason"] or f"qB complete; route as {rule.kind}"
            if (
                row["action"] == "move_remove_qbt"
                and not episode_batch
                and rule.kind in {"anime_episode", "live_action_episode"}
                and not multi_video_episode
            ):
                planned_episode_rows.append((row, rule, source))
            rows.append(row)
        except (OSError, ValueError) as exc:
            # Cleanup validation can fail after the move action was selected.
            row.update(status="review", action="review", delete_files="false")
            row["reason"] = f"review required: {exc}"
            rows.append(row)
    coalesce_new_episode_destinations(planned_episode_rows, managed_paths, pending_saves)
    file_calls = getattr(client, "_files_calls", None)
    file_cache_hits = getattr(client, "_files_cache_hits", None)
    print(
        f"SORT_PLAN_TIMING stage=route_rows seconds={time.perf_counter() - stage_started:.3f} "
        f"rows={len(rows)} file_api_calls={file_calls if file_calls is not None else 'n/a'} "
        f"file_cache_hits={file_cache_hits if file_cache_hits is not None else 'n/a'} "
        f"total_seconds={time.perf_counter() - plan_started:.3f}",
        flush=True,
    )
    return rows


def completed_qbt_title_groups(
    infos: Iterable[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    candidates: list[tuple[dict[str, Any], set[str]]] = []
    for info in infos:
        if not complete(info) or is_hnime_scope(info):
            continue
        keys = title_keys(display_title(str(info.get("name") or "")))
        if not keys:
            keys = {"hash:" + str(info.get("hash") or "").lower()}
        candidates.append((info, keys))

    parents = list(range(len(candidates)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[max(left_root, right_root)] = min(left_root, right_root)

    key_owner: dict[str, int] = {}
    for index, (_info, keys) in enumerate(candidates):
        for key in keys:
            previous = key_owner.setdefault(key, index)
            union(index, previous)

    grouped: dict[int, list[dict[str, Any]]] = {}
    for index, (info, _keys) in enumerate(candidates):
        grouped.setdefault(find(index), []).append(info)
    result = [
        sorted(group, key=lambda item: str(item.get("name") or "").casefold())
        for group in grouped.values()
    ]
    def work_order(group):
        # Indexer applies one change before refreshing siblings. Rank that
        # first opportunity, not the combined bytes of the entire season.
        sizes = [max(0, int(item.get("size") or 0)) for item in group]
        direct = all(Path(str(item.get("content_path") or "")).suffix.lower() in VIDEO_EXTENSIONS
                     for item in group)
        return (not direct, min(sizes), sum(sizes),
                min(norm(display_title(str(item.get("name") or ""))) for item in group))

    return sorted(result, key=work_order)


def coarse_qbt_managed_paths(infos: Iterable[dict[str, Any]]) -> dict[str, list[Path]]:
    managed: dict[str, list[Path]] = {}
    for info in infos:
        torrent_hash = str(info.get("hash") or "").lower()
        if not torrent_hash or is_hnime_scope(info):
            continue
        content_path = Path(str(info.get("content_path") or ""))
        if content_path.is_absolute() and content_path != Path("/"):
            managed[torrent_hash] = [content_path]
    return managed


def emit_plan_group(rows: list[dict[str, str]], cumulative: list[dict[str, str]]) -> None:
    cumulative.extend(rows)
    write_rows(PLAN, cumulative)
    print(
        "MEDIAOPS_PLAN_GROUP\t" + json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
        flush=True,
    )


def build_plan_stream(
    client: QbtClient,
    infos: Iterable[dict[str, Any]],
) -> list[dict[str, str]]:
    """Batch-fetch title-scoped library rows, then stream durable title groups."""
    plan_started = time.perf_counter()
    infos = list(infos)
    reset_file_cache = getattr(client, "reset_file_cache", None)
    if callable(reset_file_cache):
        reset_file_cache()
    cumulative: list[dict[str, str]] = []
    write_rows(PLAN, cumulative)
    managed_by_hash = coarse_qbt_managed_paths(infos)
    pending_saves = pending_save_dirs(infos)

    groups = completed_qbt_title_groups(infos)
    attempted = set(os.environ.get("QBT_SORT_ATTEMPTED", "").split(",")) - {""}
    # Never filter individual siblings out of duplicate or ownership checks.
    skipped = {i for i, group in enumerate(groups, 1)
               if all(str(item.get("hash") or "").lower() in attempted for item in group)}
    index_infos = [info for i, group in enumerate(groups, 1) if i not in skipped for info in group]
    source_by_hash: dict[str, Path | None] = {}
    hint_started = time.perf_counter()
    title_hints = library_title_hints(index_infos)
    if title_hints:
        load_library_index(index_infos, title_hints)
    else:
        reset_library_index()
    print(
        f"SORT_STREAM_LOOKUP completed={len(index_infos)} "
        f"already_attempted_groups={len(skipped)} "
        f"title_hints={len(title_hints)} hint_seconds={time.perf_counter() - hint_started:.3f} "
        "qbt_file_lists=deferred_per_title",
        flush=True,
    )

    reserved = [info for info in infos if complete(info) and is_hnime_scope(info)]
    if reserved:
        try:
            rows = build_plan(
                client, infos_override=reserved,
                managed_paths_by_hash_override=managed_by_hash,
                source_by_hash_override=source_by_hash,
                library_index_ready=True,
                reset_file_cache=False,
            )
        except (QbtError, OSError, ValueError) as exc:
            rows = []
            for info in reserved:
                row = row_base(info, None)
                row["reason"] = f"Hnime content is reserved for the dedicated _hnime workflow; {type(exc).__name__}"
                rows.append(row)
        emit_plan_group(rows, cumulative)

    for group_number, group in enumerate(groups, 1):
        group_started = time.perf_counter()
        group_sources: dict[str, Path | None] = {}
        try:
            exact_paths = qbt_paths_by_hash(group, client)
            managed_by_hash.update(exact_paths)
            if group_number in skipped:
                continue
            for info in group:
                torrent_hash = str(info.get("hash") or "").lower()
                group_sources[torrent_hash] = source_for(client, info)
            rows = build_plan(
                client, infos_override=group,
                pending_saves=pending_saves,
                managed_paths_by_hash_override=dict(managed_by_hash),
                source_by_hash_override=group_sources,
                library_index_ready=True,
                reset_file_cache=False,
            )
        except (QbtError, OSError, ValueError) as exc:
            rows = []
            for info in group:
                source = group_sources.get(str(info.get("hash") or "").lower())
                row = row_base(info, source)
                row["reason"] = f"title-group planning failed: {type(exc).__name__}: {exc}"
                rows.append(row)
        emit_plan_group(rows, cumulative)
        print(
            f"SORT_TITLE_GROUP index={group_number}/{len(groups)} qbt_rows={len(group)} "
            f"plan_rows={len(rows)} bytes={sum(max(0, int(item.get('size') or 0)) for item in group)} "
            f"seconds={time.perf_counter() - group_started:.3f}",
            flush=True,
        )

    apply_count = sum(row.get("status") == "apply" for row in cumulative)
    print(
        f"SORT_STREAM_TIMING groups={len(groups)} rows={len(cumulative)} apply_rows={apply_count} "
        f"total_seconds={time.perf_counter() - plan_started:.3f}",
        flush=True,
    )
    return cumulative


def write_rows(path: Path, rows: list[dict[str, str]]) -> None:
    write_state_payload(path, json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def write_results(path: Path, rows: list[dict[str, str]]) -> None:
    write_rows(path, rows)


def read_rows(path: Path) -> list[dict[str, str]]:
    payload = read_state_payload(path)
    if payload is not None:
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise ValueError(f"invalid SQLite sorter state: {path.name}")
        return value
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    write_rows(path, rows)
    return rows


def index_receipt_state_path() -> Path:
    return STATE_DIR / INDEX_RECEIPTS_NAME


def index_receipt_operations(result: dict[str, str]) -> list[dict[str, str]]:
    """Build exact external path events only from verified successful apply results."""
    outcome = result.get("result", "")
    success = {
        "moved_and_qbt_removed", "deleted_qbt_and_file", "deleted_qbt_duplicate_and_merged",
        "deleted_qbt_batch_duplicate", "merged_qbt_collision", "merged_qbt_batch_and_qbt_removed",
        "removed_qbt_record_retained_file",
    }
    if outcome not in success:
        return []

    operations: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add_move(source_text: object, destination_text: object) -> None:
        source = os.path.normpath(str(source_text or ""))
        destination = os.path.normpath(str(destination_text or ""))
        if not source or not destination or source == destination:
            return
        if not Path(source).is_absolute() or not Path(destination).is_absolute():
            raise ValueError("sorter index move receipt contains a non-absolute path")
        scope = str(Path(destination).parent)
        key = ("move", source, destination)
        if key not in seen:
            operations.append({
                "kind": "move", "source": source,
                "destination": destination, "destination_scope": scope,
            })
            seen.add(key)

    def add_delete(source_text: object) -> None:
        source = os.path.normpath(str(source_text or ""))
        if not source:
            return
        if not Path(source).is_absolute():
            raise ValueError("sorter index delete receipt contains a non-absolute path")
        key = ("delete", source, "")
        if key not in seen:
            operations.append({"kind": "delete", "source": source})
            seen.add(key)

    def add_merge_plan() -> None:
        for item in filter(None, result.get("merge_plan", "").split("|")):
            mode, source, destination = item.split("=>", 2)
            if mode == "move":
                add_move(source, destination)
            elif mode == "delete":
                add_delete(source)
            else:
                raise ValueError(f"unknown sorter merge operation: {mode}")

    if outcome == "merged_qbt_collision":
        for operation in json.loads(result.get("index_operations") or "[]"):
            if operation.get("kind") == "move":
                add_move(operation.get("source"), operation.get("destination"))
            elif operation.get("kind") == "delete":
                add_delete(operation.get("source"))
            else:
                raise ValueError("collision result has an invalid index operation")
    elif outcome == "merged_qbt_batch_and_qbt_removed":
        planned = json.loads(result.get("batch_members") or "[]")
        keepers = json.loads(result.get("batch_keeper_plan") or "[]")
        receipts = json.loads(result.get("member_receipts") or "[]")
        final_by_name = {str(item.get("name") or ""): item for item in receipts}
        qbt_keeper_names = {
            str(item.get("name") or "") for item in keepers if item.get("origin") == "qbt"
        }
        existing_keepers = {
            str(item.get("name") or ""): item for item in keepers if item.get("origin") == "existing"
        }
        for member in planned:
            name = str(member.get("name") or "")
            source = member.get("source")
            final = final_by_name.get(name)
            if name in qbt_keeper_names or (final and final.get("origin") == "qbt_extra"):
                if final is None:
                    raise ValueError(f"mixed-batch index receipt is missing keeper {name}")
                add_move(source, final.get("path"))
            else:
                add_delete(source)
        for name, keeper in existing_keepers.items():
            final = final_by_name.get(name)
            if final is None:
                raise ValueError(f"mixed-batch index receipt is missing existing keeper {name}")
            add_move(keeper.get("path"), final.get("path"))
    elif outcome == "deleted_qbt_batch_duplicate":
        for member in json.loads(result.get("batch_members") or "[]"):
            add_delete(member.get("source"))
        rename_from = str(result.get("rename_from") or "")
        destination_dir = str(result.get("destination_dir") or "")
        if rename_from and destination_dir:
            for keeper in json.loads(result.get("batch_keeper_plan") or "[]"):
                source = Path(str(keeper.get("path") or ""))
                old_root = Path(rename_from)
                if path_under(source, old_root):
                    add_move(source, Path(destination_dir) / source.relative_to(old_root))
    elif outcome in {"moved_and_qbt_removed", "merged_qbt_collision"}:
        members = json.loads(result.get("batch_members") or "[]")
        receipts = json.loads(result.get("member_receipts") or "[]")
        if members and receipts:
            for receipt in receipts:
                if receipt.get("source") and receipt.get("destination"):
                    add_move(receipt["source"], receipt["destination"])
        elif result.get("source") and result.get("destination"):
            add_move(result.get("source"), result.get("destination"))
        add_merge_plan()
    elif outcome in {"deleted_qbt_and_file", "deleted_qbt_duplicate_and_merged"}:
        if outcome == "deleted_qbt_and_file" and result.get("action") == "merge_qbt_batch":
            raise ValueError("batch delete result used the single-file result code")
        add_delete(result.get("source"))
        add_merge_plan()

    removed = result.get("removed_extras") or "[]"
    if removed == "[]":
        legacy = re.search(r"(?:^|; )removed_extras=(\[.*\])$", result.get("detail", ""))
        if legacy:
            removed = legacy.group(1)
    try:
        removed_items = json.loads(removed) if isinstance(removed, str) else removed
    except json.JSONDecodeError as exc:
        raise ValueError("sorter result has malformed removed-extras receipt") from exc
    if not isinstance(removed_items, list):
        raise ValueError("sorter removed-extras receipt is not a list")
    for item in removed_items:
        add_delete(item.get("path") if isinstance(item, dict) else item)
    return operations


def sync_index_receipts(results: list[dict[str, str]]) -> dict[str, int]:
    """Persist exact qB apply path changes, then idempotently submit pending receipts."""
    path = index_receipt_state_path()
    try:
        ledger = read_rows(path)
    except FileNotFoundError:
        ledger = []
    by_id = {item.get("id", ""): item for item in ledger}
    new_count = 0
    for result in results:
        for operation in index_receipt_operations(result):
            kind = operation["kind"]
            source = operation["source"]
            if kind == "move":
                destination = operation["destination"]
                scope = operation["destination_scope"]
                digest = hashlib.sha256(
                    f"{source}\0{destination}\0{scope}".encode("utf-8")
                ).hexdigest()[:32]
                endpoint = "/api/media-ops/record-external-move"
            else:
                destination = scope = ""
                digest = hashlib.sha256(f"{source}\0delete".encode("utf-8")).hexdigest()[:32]
                endpoint = "/api/media-ops/record-external-delete"
            receipt_id = f"{kind}-{digest}"
            if receipt_id not in by_id:
                receipt = {
                    "id": receipt_id, "kind": kind, "source": source,
                    "destination": destination, "destination_scope": scope,
                    "endpoint": endpoint, "state": "pending", "attempts": "0",
                    "last_error": "",
                }
                ledger.append(receipt)
                by_id[receipt_id] = receipt
                new_count += 1
    write_rows(path, ledger)

    api_url = os.environ.get("MEDIA_OPS_URL", "").strip().rstrip("/")
    if api_url:
        for receipt in ledger:
            if receipt.get("state") in {"accepted", "superseded"}:
                continue
            if receipt.get("state") != "pending":
                continue
            receipt["attempts"] = str(int(receipt.get("attempts") or 0) + 1)
            if receipt["kind"] == "move":
                payload = {
                    "sourcePath": receipt["source"],
                    "destinationPath": receipt["destination"],
                    "destinationScope": receipt["destination_scope"],
                }
            else:
                payload = {"sourcePath": receipt["source"]}
            request = Request(
                api_url + receipt["endpoint"],
                data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urlopen(request, timeout=60) as response:
                    status = getattr(response, "status", 202)
                    response.read()
                if not 200 <= int(status) < 300:
                    raise ValueError(f"Indexer receipt returned HTTP {status}")
            except (HTTPError, URLError, OSError, ValueError) as exc:
                receipt["last_error"] = f"{type(exc).__name__}: {exc}"
                continue
            receipt["state"] = "accepted"
            receipt["last_error"] = ""
        # The pending ledger is durable before requests start. If interrupted,
        # replay is safe because the Indexer endpoints derive stable receipt IDs.
        write_rows(path, ledger)

    return {
        "queued": new_count,
        "accepted": sum(item.get("state") == "accepted" for item in ledger),
        "pending": sum(item.get("state") not in {"accepted", "superseded"} for item in ledger),
        "superseded": sum(item.get("state") == "superseded" for item in ledger),
    }


def supersede_index_receipt(receipt_id: str, resolution: str) -> dict[str, str]:
    receipt_id = receipt_id.strip()
    resolution = resolution.strip()
    if not receipt_id or not resolution:
        raise ValueError("receipt ID and resolution are required")
    if len(resolution) > 1024:
        raise ValueError("receipt resolution exceeds 1024 characters")
    path = index_receipt_state_path()
    ledger = read_rows(path)
    matches = [item for item in ledger if item.get("id") == receipt_id]
    if len(matches) != 1:
        raise ValueError(f"receipt ID not found exactly once: {receipt_id}")
    receipt = matches[0]
    state = receipt.get("state", "")
    if state == "accepted":
        raise ValueError(f"accepted receipt cannot be superseded: {receipt_id}")
    if state == "superseded":
        if receipt.get("resolution") != resolution:
            raise ValueError(f"receipt already has a different resolution: {receipt_id}")
        return dict(receipt)
    if state != "pending":
        raise ValueError(f"receipt is not pending: {receipt_id}")
    receipt["state"] = "superseded"
    receipt["resolution"] = resolution
    write_rows(path, ledger)
    return dict(receipt)


def inspect_index_receipts() -> dict[str, Any]:
    try:
        ledger = read_rows(index_receipt_state_path())
    except FileNotFoundError:
        ledger = []
    pending = [
        {key: item.get(key, "") for key in (
            "id", "kind", "state", "attempts", "source", "destination",
            "destination_scope", "endpoint", "last_error",
        )}
        for item in ledger if item.get("state") not in {"accepted", "superseded"}
    ]
    superseded = [
        {key: item.get(key, "") for key in (
            "id", "kind", "state", "attempts", "source", "destination",
            "destination_scope", "endpoint", "last_error", "resolution",
        )}
        for item in ledger if item.get("state") == "superseded"
    ]
    return {
        "accepted": sum(item.get("state") == "accepted" for item in ledger),
        "pending": len(pending),
        "superseded": len(superseded),
        "receipts": pending,
        "superseded_receipts": superseded,
    }


PLAN_SUMMARY_FIELDS = (
    "hash",
    "qbt_name",
    "action",
    "status",
    "source",
    "source_size",
    "destination_dir",
    "reason",
)


def summarize_plan(path: Path) -> dict[str, Any]:
    try:
        rows = read_rows(path)
    except FileNotFoundError:
        rows = []
    counts: dict[str, int] = {}
    for row in rows:
        key = f"{row.get('action') or 'unset'}/{row.get('status') or 'unset'}"
        counts[key] = counts.get(key, 0) + 1
    return {
        "total": len(rows),
        "counts": dict(sorted(counts.items())),
        "rows": [
            {field: str(row.get(field) or "") for field in PLAN_SUMMARY_FIELDS}
            for row in rows
        ],
    }


def result_rows_for_hash(path: Path, torrent_hash: str) -> list[dict[str, str]]:
    try:
        rows = read_rows(path)
    except FileNotFoundError:
        return []
    wanted = torrent_hash.strip().lower()
    return [row for row in rows if row.get("hash", "").lower() == wanted]


def failed_result_rows(path: Path) -> list[dict[str, str]]:
    if not has_state(path):
        return []
    return [
        row for row in read_rows(path)
        if row.get("result", "").strip().casefold() in {"error", "failed"}
    ]


def sorter_state_db(path: Path) -> Path:
    return path.parent / "sorter-state.sqlite"


def ensure_sorter_state_schema(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("""CREATE TABLE IF NOT EXISTS sorter_state (
        name TEXT PRIMARY KEY,
        codec TEXT NOT NULL,
        payload BLOB NOT NULL,
        uncompressed_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )""")


def write_state_payload(path: Path, payload: bytes) -> None:
    database = sorter_state_db(path)
    database.parent.mkdir(parents=True, exist_ok=True)
    compressed = zlib.compress(payload, level=6)
    digest = hashlib.sha256(payload).hexdigest()
    with sqlite3.connect(database, timeout=60) as connection:
        ensure_sorter_state_schema(connection)
        connection.execute("""INSERT OR REPLACE INTO sorter_state
            (name,codec,payload,uncompressed_bytes,sha256,updated_at) VALUES (?,?,?,?,?,?)""",
            (path.name, "zlib", compressed, len(payload), digest, time.time_ns()))


def read_state_payload(path: Path) -> bytes | None:
    database = sorter_state_db(path)
    if database.is_file():
        with sqlite3.connect(database, timeout=60) as connection:
            ensure_sorter_state_schema(connection)
            row = connection.execute("SELECT codec,payload,uncompressed_bytes,sha256 FROM sorter_state WHERE name=?",
                                     (path.name,)).fetchone()
        if row is not None:
            codec, compressed, expected_size, expected_digest = row
            if codec != "zlib":
                raise ValueError(f"unsupported SQLite sorter-state codec for {path.name}: {codec}")
            payload = zlib.decompress(compressed)
            if len(payload) != expected_size or hashlib.sha256(payload).hexdigest() != expected_digest:
                raise ValueError(f"SQLite sorter-state integrity mismatch: {path.name}")
            return payload
    if path.is_file():
        payload = path.read_bytes()
        write_state_payload(path, payload)
        return payload
    return None


def has_state(path: Path) -> bool:
    return read_state_payload(path) is not None


def read_state_text(path: Path) -> str | None:
    payload = read_state_payload(path)
    return payload.decode("utf-8") if payload is not None else None


def qbt_has_hash(client: QbtClient, torrent_hash: str) -> bool:
    wanted = torrent_hash.lower()
    return any(str(item.get("hash") or "").lower() == wanted for item in client.info())


def qbt_info_by_hash(client: QbtClient, torrent_hash: str) -> dict[str, Any] | None:
    wanted = torrent_hash.lower()
    for item in client.info():
        if str(item.get("hash") or "").lower() == wanted:
            return item
    return None


def path_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def qbt_member_paths(
    info: dict[str, Any], client: QbtClient, *, include_disabled: bool = False,
) -> list[Path] | None:
    content = Path(str(info.get("content_path") or ""))
    if not content.is_absolute():
        return []
    if is_video(content):
        return [content]
    try:
        entries = client.files(str(info.get("hash") or ""))
    except QbtError:
        return None
    result: list[Path] = []
    for entry in entries:
        try:
            if not include_disabled and int(entry.get("priority", 1)) <= 0:
                continue
        except (TypeError, ValueError):
            return None
        name = str(entry.get("name") or "")
        if not name:
            return None
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            return None
        if content.name == relative.name:
            member_path = content
        elif relative.parts[0] == content.name:
            member_path = content.parent / relative
        else:
            member_path = content / relative
        result.append(member_path)
    return result


def qbt_owns_path(info: dict[str, Any], target: Path, client: QbtClient | None = None) -> bool:
    content = Path(str(info.get("content_path") or ""))
    if not content.is_absolute():
        return False
    overlaps_content_root = path_under(target, content) or path_under(content, target)
    if not overlaps_content_root:
        return False
    if client is None:
        return True
    members = qbt_member_paths(info, client, include_disabled=True)
    if members is None:
        return True
    return any(path_under(member, target) for member in members)


def qbt_paths_from_infos(
    infos: Iterable[dict[str, Any]], exclude_hash: str | None = None,
    client: QbtClient | None = None,
) -> list[Path]:
    result: list[Path] = []
    for info in infos:
        if exclude_hash and str(info.get("hash") or "").lower() == exclude_hash.lower():
            continue
        content = str(info.get("content_path") or "")
        if not content:
            continue
        content_path = Path(content)
        if is_video(content_path):
            result.append(content_path)
            continue
        if client is None:
            result.append(content_path)
            continue
        entries = qbt_member_paths(info, client)
        if entries is None:
            result.append(content_path)
            continue
        result.extend(entries)
    return result


def selected_plan_owners(infos, selected, sources, client):
    # A selected library move cannot touch another volume's incomplete
    # downloads. Keep their roots, and always expand manifests again at apply.
    for info in selected:
        content = Path(info.get("content_path") or "")
        source = sources.get(str(info["hash"]).lower()) or content
        if (not content.is_absolute() or path_under(content, QBT_TEMP_ROOT)
                or path_under(source, QBT_TEMP_ROOT)):
            return qbt_paths_by_hash(infos, client)
    exact, deferred = [], []
    for info in infos:
        path = Path(info.get("content_path") or "")
        if (path.parent != path and QBT_TEMP_ROOT in path.parents
                and ".." not in path.parts and not complete(info)
                and path_under(path, QBT_TEMP_ROOT)):
            deferred.append(info)
        else:
            exact.append(info)
    return {**coarse_qbt_managed_paths(deferred), **qbt_paths_by_hash(exact, client)}


def qbt_paths_by_hash(
    infos: Iterable[dict[str, Any]], client: QbtClient,
) -> dict[str, list[Path]]:
    result: dict[str, list[Path]] = {}
    for info in infos:
        torrent_hash = str(info.get("hash") or "").lower()
        if torrent_hash:
            if is_hnime_scope(info):
                continue
            result[torrent_hash] = qbt_paths_from_infos([info], client=client)
    return result


def qbt_title_matches(infos: Iterable[dict[str, Any]], title: str) -> list[dict[str, Any]]:
    if title.strip().casefold() in {"all", "*"}:
        return list(infos)
    query = norm(title)
    if not query:
        return []
    return [info for info in infos if query in norm(str(info.get("name") or ""))]


def current_qbt_paths(client: QbtClient, exclude_hash: str | None = None) -> list[Path]:
    return [
        path
        for torrent_hash, paths in qbt_paths_by_hash(client.info(), client).items()
        if exclude_hash is None or torrent_hash != exclude_hash.lower()
        for path in paths
    ]


def merge_member_matches_rule(path: Path, rule: Rule) -> bool:
    """Match by filename, or by explicit title/season folder for abbreviated releases."""
    alias_norms = [
        norm(part.strip())
        for alias in rule.aliases
        for part in alias.split(",")
        if len(norm(part.strip())) >= 5
    ]
    filename_matches = any(alias in norm(path.stem) for alias in alias_norms)
    parsed = parse_season_episode(path.name)
    if parsed is not None and rule.season is not None and parsed[0] != rule.season:
        return False
    if not filename_matches:
        if rule.season is None:
            return False
        episode = episode_key_for_rule(path, rule)
        if episode is None:
            return False
        text = re.sub(r"^\s*(?:\[[^]]*\]\s*)+", "", path.stem)
        text = text.replace(".", " ").replace("_", " ")
        marker = re.search(
            r"\bS\s*\d{1,3}\s*E\s*\d{1,4}(?:v\d+)?\b|\b\d{1,3}\s*x\s*\d{1,4}\b",
            text,
            flags=re.IGNORECASE,
        )
        if marker is None:
            marker = re.search(r"\s[-–—]\s*0*\d{1,3}(?:v\d+)?(?:\s|$)", text)
        prefix_norm = norm(text[:marker.start()] if marker else "")
        exact_alias = False
        if prefix_norm and prefix_norm not in {"episode", "episodes", "ep"}:
            numbered_stem = re.fullmatch(r"(?:episode|episodes|ep|e)?\d{1,3}(?:v\d+)?", prefix_norm)
            exact_alias = prefix_norm in {norm(alias) for alias in rule.aliases}
            if not numbered_stem and not any(
                alias in prefix_norm or (len(prefix_norm) >= 5 and prefix_norm in alias)
                for alias in alias_norms
            ) and not exact_alias:
                return False

        # A short alias is unsafe as a substring (for example, "Kiff"), but
        # an exact title prefix plus an explicit matching season marker is
        # sufficient identity evidence for an existing season member.
        context_matches = exact_alias and parsed is not None and parsed[0] == rule.season
        for parent in path.parents:
            if context_matches:
                break
            parent_norm = norm(parent.name)
            if not any(alias in parent_norm for alias in alias_norms):
                continue
            season_match = re.search(
                r"(?:^|[^a-z0-9])s\s*0*(\d{1,3})(?:[^0-9]|$)",
                parent.name,
                flags=re.IGNORECASE,
            )
            if season_match and int(season_match.group(1)) != rule.season:
                continue
            if parsed is not None or (season_match and int(season_match.group(1)) == rule.season):
                context_matches = True
                break
        if not context_matches:
            return False
    return True


def episode_key_for_rule(path: Path, rule: Rule) -> int | None:
    if rule.key == "robot_girls_z_s01_grouped_batch":
        span = robot_girls_z_group_range(path.name)
        return span[0] if span is not None else None
    if rule.key == "hyakko_s01":
        match = re.fullmatch(
            r"\[project-gxs\] Hyakko - 0*(\d{1,2}) \[10bit 720p\] \[[0-9A-F]{8}\]\.mkv",
            path.name,
            flags=re.IGNORECASE,
        )
        if match:
            episode = int(match.group(1))
            return episode if 1 <= episode <= 13 else None
        return None
    if rule.key == "future_gpx_cyber_formula_s01":
        match = re.search(r"\bEp0*(\d{1,2})(?!\d)", path.name, flags=re.IGNORECASE)
        return int(match.group(1)) if match and 1 <= int(match.group(1)) <= 37 else None
    parsed = parse_season_episode(path.name)
    if parsed is not None:
        return parsed[1] if rule.season is None or parsed[0] == rule.season else None
    episode = parse_episode(path.name, rule.season)
    if episode is not None:
        return episode
    episode = parse_compact_episode(path.name, rule.aliases, rule.season)
    if episode is not None:
        return episode
    if rule.key == "zoku_sayonara_zetsubou_sensei_s02":
        normalized = norm(path.as_posix())
        if not any(norm(alias) in normalized for alias in rule.aliases):
            return None
        match = re.search(
            r"\s[-–—]\s*e0*(\d{1,3})(?!\d)",
            path.name,
            flags=re.IGNORECASE,
        )
        if match:
            episode = int(match.group(1))
            return episode if 1 <= episode <= 13 else None
    if rule.key == "zan_sayonara_zetsubou_sensei_s03":
        normalized = norm(path.as_posix())
        if not any(norm(alias) in normalized for alias in rule.aliases):
            return None
        match = re.search(
            r"(?:\s[-–—]\s*|[-_]_?)0*(\d{1,2})(?:v\d+)?(?=[\s._\[]|$)",
            path.name,
            flags=re.IGNORECASE,
        )
        if match:
            episode = int(match.group(1))
            return episode if 1 <= episode <= 13 else None
    if rule.key == "the_girl_who_leapt_through_space_s01":
        match = re.search(
            r"sora[_ .-]+wo[_ .-]+kakeru[_ .-]+shoujo[_ .-]+0*(\d{1,2})_",
            path.name,
            flags=re.IGNORECASE,
        )
        if match:
            episode = int(match.group(1))
            return episode if 1 <= episode <= 26 else None
    if rule.season is not None:
        numbered = re.fullmatch(
            r"(?:episode|episodes|ep|e)?[ ._-]*0*(\d{1,3})(?:v\d+)?",
            path.stem,
            flags=re.IGNORECASE,
        )
        if numbered:
            return int(numbered.group(1))
    return None


def build_merge_plan(
    merge_sources: list[Path], target: Path, managed_paths: list[Path], rule: Rule,
    primary_dir: Path,
) -> tuple[list[str], list[str], int, int, list[Path]]:
    """Plan exact file-level consolidation for duplicate season directories."""
    # One owned source vetoes the whole merge. Do not scan its siblings or
    # hash cleanup candidates for a plan that cannot be applied.
    owned = [f"qB-managed:{folder}" for folder in merge_sources
             if any(path_under(managed, folder) for managed in managed_paths)]
    if owned:
        return [], owned, 0, 0, []
    items: list[str] = []
    conflicts: list[str] = []
    total_bytes = 0
    episode_members: dict[int, list[Path]] = {}
    checked_dirs: list[Path] = []
    for folder in [primary_dir, *merge_sources]:
        if not folder.is_dir() or any(folder.resolve() == item.resolve() for item in checked_dirs):
            continue
        checked_dirs.append(folder)
        for video in iter_videos(folder):
            if not merge_member_matches_rule(video, rule):
                continue
            episode = episode_key_for_rule(video, rule)
            if episode is not None:
                episode_members.setdefault(episode, []).append(video)
    duplicate_losers: set[Path] = set()
    for episode, members in sorted(episode_members.items()):
        if len(members) > 1:
            # Size and release group cannot establish equivalence between cuts.
            editions = {release_edition_status(f"{path.name} {path.parent.name}") for path in members}
            if len(editions) > 1:
                return [], [f"edition-conflict:E{episode:02d}: {', '.join(sorted(editions))}"], 0, 0, []
            _, losers = choose_existing_episode_keeper(members)
            duplicate_losers.update(losers)

    # A previous merge may have flattened the episode but left its tagged
    # subtitle wrapper in a sibling. Never infer a pairing from a number alone.
    retained_stems = {
        members[0].stem.casefold() for members in episode_members.values()
        if len(members) == 1 and members[0].parent == primary_dir
        and any(len(norm(alias)) >= 5 and norm(alias) in norm(members[0].stem)
                for alias in rule.aliases)
    }
    for source_dir in merge_sources:
        source_files = iter_library_files(source_dir)
        matching_videos = [
            path for path in source_files
            if path.suffix.lower() in VIDEO_EXTENSIONS and merge_member_matches_rule(path, rule)
        ]
        matching_video_stems = {
            (path.parent.resolve(), path.stem.casefold()) for path in matching_videos
        }
        for source_file in source_files:
            if source_file.suffix.lower() in VIDEO_EXTENSIONS:
                if not merge_member_matches_rule(source_file, rule):
                    continue
                if source_file in duplicate_losers:
                    continue
            elif source_file.suffix.lower() in SUBTITLE_EXTENSIONS:
                stem = source_file.stem.casefold()
                paired = any(
                    parent == source_file.parent.resolve()
                    and (stem == video_stem or stem.startswith(video_stem + ".") or stem.startswith(video_stem + " "))
                    for parent, video_stem in matching_video_stems
                )
                if not paired and source_file.parent.parent == source_dir:
                    base, dot, tag = stem.rpartition(".")
                    paired = (
                        bool(dot) and base in retained_stems
                        and re.fullmatch(r"\[[\w-]+\]", tag) is not None
                        and source_file.parent.name.casefold() == base + tag
                        and release_edition_status(source_dir.name) == release_edition_status(primary_dir.name)
                        and not any(p.parent == source_file.parent for p in source_files
                                    if p.suffix.lower() in VIDEO_EXTENSIONS)
                    )
                if not paired:
                    continue
            destination = target / source_file.name
            if destination.exists():
                try:
                    same = (
                        destination.stat().st_size == source_file.stat().st_size
                        and source_file.read_bytes() == destination.read_bytes()
                    )
                except OSError:
                    same = False
                if same:
                    items.append(f"delete=>{source_file}=>{destination}")
                    total_bytes += source_file.stat().st_size
                else:
                    conflicts.append(f"collision:{source_file}=>{destination}")
                continue
            items.append(f"move=>{source_file}=>{destination}")
            total_bytes += source_file.stat().st_size
    managed = {path.resolve() for path in managed_paths}
    cleanup_losers = [path for path in duplicate_losers if path.resolve() not in managed]
    return items, conflicts, len(items), total_bytes, sorted(
        cleanup_losers, key=lambda path: str(path).casefold(),
    )


def merge_transfer_partial_path(source: Path, destination: Path) -> Path:
    key = hashlib.sha256(f"{source}\0{destination}".encode()).hexdigest()[:24]
    return destination.parent / f".indexer-merge-{key}.partial"


def move_merge_item(source: Path, destination: Path, pins: PinnedPaths | None = None) -> None:
    if not source.exists():
        if destination.is_file():
            return
        raise OSError(f"planned merge source missing: {source}")
    if destination.exists():
        if source.is_file() and destination.is_file() and same_file(source, destination):
            source.unlink()
            partial = merge_transfer_partial_path(source, destination)
            if partial.exists() and same_file(partial, destination):
                partial.unlink()
            return
        raise OSError(f"planned merge destination occupied: {destination}")

    source_path = pins.resolve(source) if pins else source
    destination_path = pins.resolve(destination) if pins else destination
    if source_path.resolve(strict=True) != source or destination_path.resolve(strict=False) != destination:
        raise ValueError("merge path no longer resolves to its planned mount location")
    if source_path.is_symlink() or not source_path.is_file():
        raise ValueError(f"planned merge source is not a regular file: {source}")
    source_info = source_path.stat(follow_symlinks=False)
    if source_info.st_nlink != 1:
        raise ValueError(f"planned merge source has an unexpected hard-link count: {source}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    if pins:
        pins.recheck()
    try:
        source_path.rename(destination_path)
        moved = destination_path.stat(follow_symlinks=False)
        # ctime changes on a same-filesystem rename on common filesystems.
        if ((moved.st_dev, moved.st_ino, moved.st_size, moved.st_mtime_ns)
                != (source_info.st_dev, source_info.st_ino, source_info.st_size,
                    source_info.st_mtime_ns) or source_path.exists()):
            raise OSError(f"same-volume merge move did not preserve file identity: {source}")
        if pins:
            pins.recheck()
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    partial = merge_transfer_partial_path(source, destination)
    partial_path = pins.resolve(partial) if pins else partial
    if partial_path.resolve(strict=False) != partial:
        raise ValueError(f"merge partial path no longer resolves to its planned destination mount: {partial}")
    source_fd = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
    partial_fd = -1
    try:
        before = os.fstat(source_fd)
        source_identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        if source_identity != (
            source_info.st_dev, source_info.st_ino, source_info.st_size,
            source_info.st_mtime_ns, source_info.st_ctime_ns,
        ) or not stat.S_ISREG(before.st_mode):
            raise ValueError(f"planned merge source changed before cross-volume copy: {source}")
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        partial_fd = os.open(partial_path, flags, 0o600)
        partial_info = os.fstat(partial_fd)
        if (not stat.S_ISREG(partial_info.st_mode) or partial_info.st_nlink != 1
                or partial_info.st_size > before.st_size):
            raise ValueError(f"merge partial is not a resumable prefix: {partial}")
        os.lseek(source_fd, 0, os.SEEK_SET)
        os.lseek(partial_fd, 0, os.SEEK_SET)
        copied = 0
        digest = hashlib.sha256()
        while block := os.read(source_fd, 1024 * 1024):
            digest.update(block)
            if copied < partial_info.st_size:
                prefix = os.read(partial_fd, min(len(block), partial_info.st_size - copied))
                if prefix != block[:len(prefix)]:
                    raise ValueError(f"existing merge partial does not match source prefix: {partial}")
                remainder = block[len(prefix):]
            else:
                remainder = block
            view = memoryview(remainder)
            while view:
                written = os.write(partial_fd, view)
                view = view[written:]
            copied += len(block)
            if copied % (512 * 1024 * 1024) < len(block):
                print(f"MERGE_COPY_PROGRESS bytes={copied} source={source}", flush=True)
        if copied != before.st_size:
            raise OSError(f"cross-volume merge copied {copied} of {before.st_size} bytes: {source}")
        os.fchmod(partial_fd, stat.S_IMODE(before.st_mode))
        os.utime(partial_fd, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.fsync(partial_fd)
        current_source = os.fstat(source_fd)
        if (current_source.st_dev, current_source.st_ino, current_source.st_size,
                current_source.st_mtime_ns, current_source.st_ctime_ns) != source_identity:
            raise ValueError(f"source changed during cross-volume merge copy: {source}")
        os.lseek(partial_fd, 0, os.SEEK_SET)
        copied_digest = hashlib.sha256()
        while block := os.read(partial_fd, 1024 * 1024):
            copied_digest.update(block)
        expected_digest = digest.hexdigest()
        if copied_digest.hexdigest() != expected_digest:
            raise OSError(f"cross-volume merge copy verification failed: {partial}")
        if pins:
            pins.recheck()
        try:
            os.link(partial_path, destination_path, follow_symlinks=False)
        except FileExistsError:
            if not destination_path.is_file() or sha256_file(destination_path) != expected_digest:
                raise OSError(f"merge destination appeared with different content: {destination}")
        destination_info = destination_path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(destination_info.st_mode) or destination_info.st_size != before.st_size
                or sha256_file(destination_path) != expected_digest):
            raise OSError(f"cross-volume merge destination verification failed: {destination}")
        if partial_path.exists() and os.path.samefile(partial_path, destination_path):
            partial_path.unlink()
        if pins:
            pins.recheck()
        latest = source_path.stat(follow_symlinks=False)
        if (latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns) != source_identity:
            raise ValueError(f"source changed before cross-volume retirement: {source}")
        source_path.unlink()
        if pins:
            pins.recheck()
        if source_path.exists() or not destination_path.is_file() or sha256_file(destination_path) != expected_digest:
            raise OSError(f"cross-volume merge retirement did not verify: {source}")
    finally:
        os.close(source_fd)
        if partial_fd >= 0:
            os.close(partial_fd)


def apply_merge_items(
    serialized: str, merge_sources: str, pins: PinnedPaths | None = None,
) -> None:
    for item in filter(None, serialized.split("|")):
        mode, source_text, destination_text = item.split("=>", 2)
        source = Path(source_text)
        destination = Path(destination_text)
        if mode == "move":
            move_merge_item(source, destination, pins)
        elif mode == "delete":
            if not source.exists():
                continue
            if not destination.exists() or not same_file(source, destination):
                raise OSError(f"planned duplicate changed: {source}")
            source.unlink()
        else:
            raise ValueError(f"unknown merge operation: {mode}")

    for source_text in filter(None, merge_sources.split(";")):
        source_dir = Path(source_text)
        if not source_dir.exists():
            continue
        directories = sorted(
            (path for path in source_dir.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in [*directories, source_dir]:
            try:
                directory.rmdir()
            except OSError:
                pass


class MoveMeter:
    """Observe growth, never infer transfer speed from an atomic rename or allocation."""

    def __init__(self, targets: list[tuple[Path, int]]):
        self.targets = targets
        self.cursor = 0
        self.previous = None

    def sample(self, path: Path, expected: int, info: os.stat_result, now: float) -> None:
        previous = self.previous
        self.previous = None
        if not 0 < info.st_size < expected:
            return
        key = (path, info.st_dev, info.st_ino)
        self.previous = (key, info.st_size, now)
        if previous is None or previous[0] != key:
            return
        delta = info.st_size - previous[1]
        elapsed = round((now - previous[2]) * 1000)
        if delta >= 0 and elapsed > 0:
            print(f"QB MOVE PROGRESS bytes={delta} elapsed_ms={elapsed}", flush=True)

    def poll(self, directory: Path) -> None:
        # Bound remote metadata reads. Stay on a growing member until it finishes.
        if not self.targets:
            return
        try:
            with PinnedPaths([directory]) as pins:
                for _ in range(min(3, len(self.targets))):
                    path, size = self.targets[self.cursor]
                    relative = path.relative_to(directory)
                    if ".." in relative.parts:
                        return
                    try:
                        info = pins.resolve(path).lstat()
                    except FileNotFoundError:
                        info = None
                    if info and 0 < info.st_size < size:
                        self.sample(path, size, info, time.monotonic())
                        return
                    self.previous = None
                    self.cursor = (self.cursor + 1) % len(self.targets)
        except (OSError, RuntimeError, ValueError):
            # Telemetry is not evidence of a safe move. Keep normal verification.
            self.previous = None


def apply_qbt_collision_merge(client: QbtClient, row: dict[str, str]) -> list[dict[str, str]]:
    torrent_hash = row["hash"]
    info = qbt_info_by_hash(client, torrent_hash)
    if info is None or not complete(info):
        raise QbtError("collision torrent is no longer present and complete")
    entries = client.files(torrent_hash)
    original_members = torrent_member_paths(client, info, entries=entries)
    original_by_name = {path.name: path for _, path in original_members}
    if len(original_by_name) != len(original_members):
        raise ValueError("qB collision members have duplicate basenames")
    destination_dir = Path(row["destination_dir"])
    stage = destination_dir.parent / f".qbt-collision-{torrent_hash[:12]}"
    if stage.exists():
        raise OSError(f"collision staging path already exists: {stage}")
    destination_dir.mkdir(parents=True, exist_ok=True)
    meter = MoveMeter([(stage / entry["name"], int(entry["size"])) for entry in entries
                       if entry.get("name") and entry.get("size")])
    client.set_location(torrent_hash, stage)
    deadline = time.monotonic() + 180
    staged_info: dict[str, Any] | None = None
    staged_members: list[tuple[dict[str, Any], Path]] = []
    while time.monotonic() < deadline:
        staged_info = qbt_info_by_hash(client, torrent_hash)
        if staged_info is not None:
            staged_members = torrent_member_paths(client, staged_info)
            if len(staged_members) >= len(entries) and all(under_root(path, stage) for _, path in staged_members):
                break
        meter.poll(stage)
        time.sleep(1)
    if staged_info is None or len(staged_members) < len(entries):
        raise QbtError("qB collision staging did not expose every torrent member")

    by_name = {path.name: path for _, path in staged_members}
    for entry in entries:
        member_name = Path(str(entry.get("name") or "")).name
        source = by_name.get(member_name)
        if source is None:
            raise OSError(f"staged qB member missing: {member_name}")
        target = destination_dir / member_name
        if target.exists() and not same_file(source, target):
            raise OSError(f"collision content differs: {target}")

    client.delete(torrent_hash, False)
    time.sleep(1)
    if qbt_has_hash(client, torrent_hash):
        raise QbtError("qB collision record remained after deleteFiles=false")

    index_operations: list[dict[str, str]] = []
    for entry in entries:
        member_name = Path(str(entry.get("name") or "")).name
        source = by_name[member_name]
        original = original_by_name.get(member_name)
        if original is None:
            raise OSError(f"original qB collision member is not resolved: {member_name}")
        target = destination_dir / member_name
        if target.exists():
            source.unlink()
            index_operations.append({"kind": "delete", "source": str(original)})
        else:
            source.rename(target)
            index_operations.append({
                "kind": "move", "source": str(original), "destination": str(target),
            })
    for directory in sorted((path for path in stage.rglob("*") if path.is_dir()), key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    stage.rmdir()
    for entry in entries:
        target = destination_dir / Path(str(entry.get("name") or "")).name
        if not target.is_file() or target.stat().st_size != int(entry.get("size") or -1):
            raise OSError(f"collision merge verification failed: {target}")
    print(f"MERGED_QBT_COLLISION\t{torrent_hash}\t{destination_dir}")
    return index_operations


def remove_empty_qbt_source_dirs(info: dict[str, Any], client: QbtClient) -> None:
    candidates = {
        Path(str(info.get("content_path") or "")),
        Path(str(info.get("save_path") or "")),
    }
    managed_paths = current_qbt_paths(client)
    for directory in sorted(candidates, key=lambda path: len(path.parts), reverse=True):
        if not directory.is_absolute() or not directory.is_dir() or directory.is_symlink():
            continue
        if any(path_under(path, directory) for path in managed_paths):
            continue
        try:
            directory.rmdir()
            print(f"REMOVED_EMPTY_QBT_SOURCE_DIR\t{directory}", flush=True)
        except OSError:
            pass


def remove_empty_source_directory(
    path: Path, managed_paths: Iterable[Path], allowed_roots: Iterable[Path],
) -> bool:
    target = Path(path)
    if not target.is_absolute() or target == Path("/"):
        raise ValueError("empty source directory must be a non-root absolute path")
    if target.is_symlink() or not target.is_dir():
        raise ValueError(f"empty source directory is missing or not a real directory: {target}")
    if not any(
        target.resolve() != root.resolve() and path_under(target, root)
        for root in allowed_roots
    ):
        raise ValueError(f"empty source directory is outside the approved media roots: {target}")
    if any(
        path_under(managed, target)
        for managed in managed_paths
    ):
        raise ValueError(f"qBittorrent still owns a path overlapping the directory: {target}")
    target.rmdir()
    return True


def apply_qbt_batch_move(
    client: QbtClient, row: dict[str, str], info: dict[str, Any],
    *, verify_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    torrent_hash = row["hash"]
    destination_dir = Path(row["destination_dir"])
    planned = json.loads(row.get("batch_members") or "[]")
    if not planned:
        raise ValueError("qB batch member manifest is empty")
    current = qbt_batch_manifest(client, info, destination_dir)
    with_cover = any("flat_destination" in m and Path(m["name"]).name == "folder.jpg" for m in planned)
    if with_cover:
        current = batch_with_cover(client, info, current, destination_dir)
    expected = [
        {key: member[key] for key in ("name", "source", "destination", "size")}
        for member in planned
    ]
    actual = [
        {key: member[key] for key in ("name", "source", "destination", "size")}
        for member in current
    ]
    if actual != expected:
        raise ValueError("qB batch member layout changed since the plan")
    flatten = any("flat_destination" in member for member in planned)
    specials = flatten and reviewed_specials_wrapper(current, destination_dir)
    if flatten and (not (specials or plain_batch_wrapper(current, destination_dir)) or any(
        member.get("flat_destination") != str(destination_dir / Path(member["name"]).name)
        for member in planned
    )):
        raise ValueError("reviewed flat batch destination or release folder changed")
    if len({member["name"] for member in planned}) != len(planned):
        raise ValueError("qB batch member names are not unique")
    for member in planned:
        source = Path(str(member["source"]))
        destination = Path(str(member["destination"]))
        if not source.is_file() or source.stat().st_size != int(member["size"]):
            raise ValueError(f"qB batch source changed before decode: {source}")
        if destination.exists() and destination != source:
            raise ValueError(f"qB batch destination is occupied: {destination}")

    decoded_members: set[str] = set()
    for index, member in enumerate(planned, 1):
        source = Path(str(member["source"]))
        name = str(member["name"])
        if verify_names is not None and name in verify_names:
            print(f"FULL BATCH DECODE [{index}/{len(planned)}] {source}", flush=True)
            try:
                verify_media_integrity(source)
                decoded_members.add(name)
            except Exception as exc:
                raise ValueError(f"qB batch source integrity check failed; torrent and files retained: {exc}") from exc

    destination_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"[{row.get('qbt_name', torrent_hash)}] qB batch move "
        f"{info.get('content_path') or info.get('save_path')} -> {destination_dir}",
        flush=True,
    )
    client.set_location(torrent_hash, destination_dir)
    meter = MoveMeter([(Path(member["destination"]), int(member["size"])) for member in planned])
    deadline = time.monotonic() + 180
    moved_members: list[dict[str, Any]] | None = None
    while time.monotonic() < deadline:
        latest = qbt_info_by_hash(client, torrent_hash)
        if latest is None:
            break
        try:
            observed = qbt_batch_manifest(client, latest, destination_dir)
            if with_cover:
                observed = batch_with_cover(client, latest, observed, destination_dir)
        except (OSError, QbtError, ValueError):
            observed = []
        if len(observed) == len(planned) and all(
            Path(str(item["source"])) == Path(str(item["destination"]))
            and int(item["size"]) == int(planned[index]["size"])
            and item["name"] == planned[index]["name"]
            for index, item in enumerate(observed)
        ):
            moved_members = observed
            break
        meter.poll(destination_dir)
        time.sleep(1)
    if moved_members is None:
        raise QbtError("qB batch move did not expose every exact member at its planned destination")

    receipts: list[dict[str, Any]] = []
    for member in planned:
        destination = Path(str(member["destination"]))
        if not destination.is_file() or destination.stat().st_size != int(member["size"]):
            raise OSError(f"qB batch destination size verification failed: {destination}")
        receipts.append({
            "name": member["name"],
            "source": member["source"],
            "destination": str(destination),
            "size": int(member["size"]),
            "decode_verified": str(member["name"]) in decoded_members,
            "sha256": "",
        })

    client.delete(torrent_hash, False)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and qbt_has_hash(client, torrent_hash):
        time.sleep(1)
    if qbt_has_hash(client, torrent_hash):
        raise QbtError("qB batch content moved and verified, but the torrent record remains")
    if flatten:
        keepers = [dict(item, origin="qbt", path=item["destination"]) for item in receipts]
        with PinnedPaths([destination_dir], write=True) as pins:
            flatten_mixed_qbt_keepers(client, destination_dir, keepers, torrent_hash, pins=pins,
                                      nested_specials=specials)
            pins.recheck()
        for receipt, keeper in zip(receipts, keepers):
            receipt["destination"] = keeper["path"]
    remove_empty_qbt_source_dirs(info, client)
    return receipts


def flatten_mixed_qbt_keepers(
    client: QbtClient, destination_dir: Path, receipts: list[dict[str, Any]], torrent_hash: str,
    *, pins: PinnedPaths | None = None, nested_specials: bool = False,
) -> int:
    """Flatten retained qB episode files after qB has relinquished the batch."""
    if qbt_has_hash(client, torrent_hash):
        raise ValueError(f"qB still manages mixed batch; flatten refused: {torrent_hash}")
    managed_paths = current_qbt_paths(client)
    grouped: dict[Path, list[dict[str, Any]]] = {}
    for receipt in receipts:
        if receipt.get("origin") != "qbt":
            continue
        current = Path(str(receipt.get("path") or ""))
        relative = current.relative_to(destination_dir)
        if len(relative.parts) == 1:
            continue
        if len(relative.parts) != (3 if nested_specials else 2) or ".." in relative.parts:
            raise ValueError(f"mixed qB keeper has an unexpected nested path: {current}")
        if nested_specials and (current.parent.name != "Specials" or current.parent.parent.is_symlink()
                                or set(current.parent.parent.iterdir()) != {current.parent} or not pins):
            raise ValueError("Unexpected outer specials wrapper")
        grouped.setdefault(current.parent, []).append(receipt)

    for wrapper, members in grouped.items():
        if wrapper.is_symlink() or not wrapper.is_dir():
            if all(
                not Path(str(item.get("path") or "")).exists()
                and (destination_dir / Path(str(item.get("path") or "")).name).is_file()
                for item in members
            ):
                continue
            raise ValueError(f"mixed qB wrapper directory is missing or unsafe: {wrapper}")
        if any(path_under(managed, wrapper) or path_under(wrapper, managed) for managed in managed_paths):
            raise ValueError(f"mixed qB wrapper is still owned by another torrent: {wrapper}")
        planned_children = {
            Path(str(item.get("path") or "")).resolve()
            for item in members
            if Path(str(item.get("path") or "")).exists()
        }
        children = list(wrapper.iterdir())
        if any(child.is_symlink() for child in children):
            raise ValueError(f"mixed qB wrapper contains a symlink: {wrapper}")
        actual_files = {child.resolve() for child in children if child.is_file()}
        if actual_files != planned_children or any(child.is_dir() for child in children):
            raise ValueError(f"mixed qB wrapper contains unplanned files: {wrapper}")
        for child in children:
            target = destination_dir / child.name
            if target.exists() or target.is_symlink() or target in managed_paths:
                raise FileExistsError(f"occupied or managed flat destination: {target}")

    flattened = 0
    for receipt in receipts:
        if receipt.get("origin") != "qbt":
            continue
        current = Path(str(receipt.get("path") or ""))
        relative = current.relative_to(destination_dir)
        if len(relative.parts) == 1:
            continue
        if len(relative.parts) != (3 if nested_specials else 2):
            raise ValueError(f"mixed qB keeper has an unexpected nested path: {current}")
        wrapper = current.parent
        target = destination_dir / current.name
        if wrapper.is_symlink() or not wrapper.is_dir():
            if not current.exists() and target.is_file():
                if (
                    target.stat().st_size != int(receipt["size"])
                    or (
                        receipt.get("sha256")
                        and sha256_file(target) != receipt.get("sha256")
                    )
                ):
                    raise ValueError(f"mixed qB flat keeper failed recovery verification: {target}")
                receipt["path"] = str(target)
                flattened += 1
                continue
            raise ValueError(f"mixed qB wrapper directory is missing or unsafe: {wrapper}")
        if current.exists():
            if current.is_symlink() or not current.is_file() or current.stat().st_size != int(receipt["size"]):
                raise ValueError(f"mixed qB keeper changed before flattening: {current}")
            if receipt.get("sha256") and sha256_file(current) != receipt.get("sha256"):
                raise ValueError(f"mixed qB keeper failed pre-flatten verification: {current}")
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"mixed qB flat destination is occupied: {target}")
            if pins:
                parent = pins.resolve(destination_dir)
                pins.recheck()
                (parent / relative).rename(parent / current.name)
            else:
                current.rename(target)
        elif not target.is_file():
            raise FileNotFoundError(f"mixed qB keeper missing at wrapper and flat paths: {current}")

        if (
            target.stat().st_size != int(receipt["size"])
            or (
                receipt.get("sha256")
                and sha256_file(target) != receipt.get("sha256")
            )
        ):
            raise OSError(f"mixed qB keeper verification failed after flattening: {target}")
        if wrapper.exists() and not any(wrapper.iterdir()):
            if pins:
                pins.recheck()
                empty = pins.resolve(destination_dir) / relative.parent
                empty.rmdir()
                if nested_specials:
                    pins.recheck()
                    empty.parent.rmdir()
            else:
                wrapper.rmdir()
        receipt["path"] = str(target)
        flattened += 1
        print(f"FLATTENED_MIXED_QBT_KEEPER\t{torrent_hash}\t{target}", flush=True)
    return flattened


def remove_qbt_hash_partfile(
    client: QbtClient, row: dict[str, str], cleanup_raw: str | None = None,
) -> int:
    entries = cleanup_entries(cleanup_raw if cleanup_raw is not None else row.get("cleanup_extras", "[]"))
    if not entries:
        return 0
    if len(entries) != 1:
        raise ValueError("qB partfile cleanup plan is not singular")
    entry = entries[0]
    original = Path(str(entry["path"]))
    expected_names = {f"{row['hash']}.parts", f".{row['hash']}.parts"}
    roots = [Path(item) for item in filter(None, row.get("merge_sources", "").split(";"))]
    destination_dir = Path(row["destination_dir"])
    containing_roots = [root for root in roots if path_under(original, root)]
    if (
        original.name not in expected_names
        or not re.fullmatch(r"[a-f0-9]{40}", str(row.get("hash") or ""))
        or len(containing_roots) != 1
    ):
        raise ValueError("cleanup is not the exact qB-owned hash partfile under one source root")
    candidates = [original, destination_dir / original.name]
    present = [path for path in candidates if path.exists()]
    if len(present) > 1:
        raise ValueError("qB partfile exists at both old and new paths")
    if not present:
        return 0
    candidate = present[0]
    if (
        candidate.is_symlink()
        or not candidate.is_file()
        or candidate.stat().st_size != int(entry["size"])
        or sha256_file(candidate) != entry["sha256"]
    ):
        raise ValueError(f"qB partfile changed before exact cleanup: {candidate}")
    return len(delete_cleanup_entries(cleanup_snapshot([candidate]), client))


def remove_robot_girls_z_qbt_partfile(client: QbtClient, row: dict[str, str]) -> int:
    return remove_qbt_hash_partfile(client, row)


def rename_qbt_mixed_batch_collision_members(
    client: QbtClient,
    row: dict[str, str],
    info: dict[str, Any],
    planned: list[dict[str, Any]],
    episode_by_name: dict[str, int | None],
    keeper_by_episode: dict[int, dict[str, Any]],
    destination_dir: Path,
    rule: Rule,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    collisions = [
        member
        for member in planned
        if episode_by_name.get(str(member["name"])) is not None
        and keeper_by_episode[int(episode_by_name[str(member["name"])])].get("origin") == "existing"
        and Path(str(member["destination"]))
        == Path(str(keeper_by_episode[int(episode_by_name[str(member["name"])])].get("destination") or ""))
        and Path(str(member["destination"])).is_file()
    ]
    if not collisions:
        return planned, info

    save_path = Path(str(info.get("save_path") or ""))
    if not save_path.is_absolute():
        raise ValueError("qB save path is unresolved while protecting mixed-batch keepers")
    renamed_names: dict[str, str] = {}
    for member in collisions:
        source = Path(str(member["source"]))
        try:
            relative = source.relative_to(save_path)
        except ValueError as exc:
            raise ValueError(f"qB mixed-batch loser is outside its save path: {source}") from exc
        if relative.as_posix() != str(member["name"]):
            raise ValueError(f"qB mixed-batch member path changed before collision rename: {source}")
        new_relative = relative.with_name(
            f"{relative.stem}.qbt-duplicate-{row['hash'][:8]}{relative.suffix}"
        )
        new_source = save_path / new_relative
        new_destination = destination_dir / new_relative
        if new_source.exists() or new_destination.exists():
            raise FileExistsError(f"qB mixed-batch collision staging name is occupied: {new_source}")
        client.rename_file(row["hash"], relative.as_posix(), new_relative.as_posix())
        renamed_names[str(member["name"])] = new_relative.as_posix()
        print(
            f"QBT_RENAMED_MIXED_BATCH_LOSER\t{row['hash']}\t{relative.as_posix()}\t{new_relative.as_posix()}",
            flush=True,
        )

    deadline = time.monotonic() + 30
    latest: dict[str, Any] | None = None
    renamed_manifest: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        latest = qbt_info_by_hash(client, row["hash"])
        if latest is not None:
            try:
                renamed_manifest = qbt_batch_manifest(client, latest, destination_dir)
            except (OSError, QbtError, ValueError):
                renamed_manifest = []
            names = {str(item["name"]) for item in renamed_manifest}
            if all(new_name in names for new_name in renamed_names.values()) and all(
                old_name not in names for old_name in renamed_names
            ):
                break
        time.sleep(1)
    names = {str(item["name"]) for item in renamed_manifest}
    if latest is None or not renamed_manifest or not all(
        new_name in names for new_name in renamed_names.values()
    ) or any(old_name in names for old_name in renamed_names):
        raise QbtError("qB mixed-batch duplicate filename rename did not verify")
    print(
        f"QBT_MIXED_BATCH_COLLISIONS_STAGED\t{row['hash']}\tcount={len(renamed_names)}",
        flush=True,
    )
    return renamed_manifest, latest


def apply_qbt_batch_mixed(
    client: QbtClient, row: dict[str, str], info: dict[str, Any],
    *, removed_extras: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Move a batch with qB, then consolidate its per-episode keeper selection."""
    planned = json.loads(row.get("batch_members") or "[]")
    keepers = json.loads(row.get("batch_keeper_plan") or "[]")
    if not planned or not keepers:
        raise ValueError("mixed qB batch keeper plan is incomplete")

    rule = rule_for(client, info, Path(str(row.get("source") or "")))
    if rule is None or rule.kind not in {"anime_batch", "anime_episode", "live_action_episode"}:
        raise ValueError("mixed qB batch no longer maps to its planned title and season")
    rule = expand_manual_rule_aliases(rule)
    current = qbt_batch_manifest(client, info, Path(row["destination_dir"]))
    keys = ("name", "source", "destination", "size")
    if [{key: item[key] for key in keys} for item in current] != [
        {key: item[key] for key in keys} for item in planned
    ]:
        raise ValueError("qB batch member layout changed since mixed keeper planning")

    episode_by_name = {
        str(item["name"]): episode_key_for_rule(Path(str(item["name"])), rule)
        for item in planned
    }
    extra_names = {
        name for name, episode in episode_by_name.items()
        if episode is None and is_numbered_batch_extra(name)
    }
    invalid_members = {
        name for name, episode in episode_by_name.items()
        if episode is None and name not in extra_names
    }
    episode_by_name = {
        name: episode for name, episode in episode_by_name.items() if episode is not None
    }
    keeper_by_episode = {int(item["episode"]): item for item in keepers}
    origins = {str(item.get("origin")) for item in keepers}
    qbt_episodes = set(episode_by_name.values())
    keeper_episodes = set(keeper_by_episode)
    existing_episode_values = json.loads(row.get("batch_existing_episodes") or "[]")
    if (not isinstance(existing_episode_values, list)
            or any(type(value) is not int or value <= 0 for value in existing_episode_values)
            or len(set(existing_episode_values)) != len(existing_episode_values)):
        raise ValueError("mixed batch existing-episode allowlist is malformed")
    allowed_existing_episodes = set(existing_episode_values)
    existing_only_episodes = keeper_episodes - qbt_episodes
    merge_roots = [Path(item) for item in filter(None, row.get("merge_sources", "").split(";"))]
    if (
        invalid_members
        or len(extra_names) != len(planned) - len(episode_by_name)
        or len(qbt_episodes) != len(episode_by_name)
        or not qbt_episodes.issubset(keeper_episodes)
        or existing_only_episodes != allowed_existing_episodes
        or any(keeper_by_episode[episode].get("origin") != "existing"
               for episode in existing_only_episodes)
        or len(keeper_by_episode) != len(keepers)
        or not origins.issubset({"qbt", "existing"})
        or "qbt" not in origins
    ):
        raise ValueError("mixed keeper selection does not cover the exact qB episode manifest")

    destination_dir = Path(row["destination_dir"])
    qbt_destinations = {Path(str(item["destination"])) for item in planned}
    existing_destinations: set[Path] = set()
    other_managed = current_qbt_paths(client, exclude_hash=row["hash"])
    for keeper in keepers:
        episode = int(keeper["episode"])
        member = next(
            (item for item in planned if episode_by_name.get(str(item["name"])) == episode),
            None,
        )
        if keeper.get("origin") == "qbt":
            if member is None or Path(str(keeper.get("path") or "")) != Path(str(member["destination"])):
                raise ValueError(f"qB keeper path changed for episode {episode}")
            continue

        source = Path(str(keeper.get("path") or ""))
        destination = Path(str(keeper.get("destination") or ""))
        size = int(keeper.get("size") or 0)
        digest = str(keeper.get("sha256") or "")
        if (
            source.is_symlink()
            or not source.is_file()
            or source.stat().st_size != size
            or sha256_file(source) != digest
            or not digest
            or destination.parent != destination_dir
            or (
                destination in qbt_destinations
                and (member is None or destination != Path(str(member["destination"])))
            )
            or (destination.exists() and destination != source)
            or any(path_under(managed, source) or path_under(source, managed) for managed in other_managed)
        ):
            raise ValueError(f"existing mixed keeper is missing, changed, managed, or collides: {source}")
        if episode in allowed_existing_episodes and (
            episode_key_for_rule(source, rule) != episode
            or not any(source.parent == root for root in merge_roots)
        ):
            raise ValueError(f"existing-only episode is outside its reviewed source folder: {source}")
        if sha256_file(source) != digest:
            raise ValueError(f"existing mixed keeper changed after collision planning: {source}")
        existing_destinations.add(destination)

    cleanup = row.get("cleanup_extras", "[]")
    cleanup_items = cleanup_entries(cleanup)
    expected_partfiles = {f"{row['hash']}.parts", f".{row['hash']}.parts"}
    partfile_items = [item for item in cleanup_items if Path(str(item["path"])).name in expected_partfiles]
    if len(partfile_items) > 1:
        raise ValueError("mixed batch has multiple qB hash partfiles")
    ordinary_cleanup = json.dumps(
        [item for item in cleanup_items if item not in partfile_items], separators=(",", ":"),
    )
    verify_cleanup_entries(cleanup, current_qbt_paths(client))
    merge_roots = [Path(item) for item in filter(None, row.get("merge_sources", "").split(";"))]
    cleanup_dirs = json.loads(row.get("batch_cleanup_dirs") or "[]")
    removable_existing = {
        Path(str(entry["path"])).resolve() for entry in cleanup_entries(cleanup)
    }
    removable_existing.update(
        Path(str(item["path"])).resolve() for item in keepers if item.get("origin") == "existing"
    )
    removable_existing.update(
        Path(str(item["source"])).resolve() for item in planned
    )
    for directory_text in cleanup_dirs:
        directory = Path(directory_text)
        if (
            not directory.is_absolute()
            or directory.is_symlink()
            or not directory.is_dir()
            or not any(path_under(directory, root) for root in merge_roots)
        ):
            raise ValueError(f"mixed batch cleanup directory is missing or outside planned aliases: {directory}")
        descendants = list(directory.rglob("*"))
        if any(path.is_symlink() for path in descendants):
            raise ValueError(f"mixed batch cleanup directory contains a symlink: {directory}")
        files = {path.resolve() for path in descendants if path.is_file()}
        if not files.issubset(removable_existing):
            raise ValueError(f"mixed batch cleanup directory contains an unplanned file: {directory}")

    planned, info = rename_qbt_mixed_batch_collision_members(
        client, row, info, planned, episode_by_name, keeper_by_episode, destination_dir, rule,
    )
    episode_by_name = {
        str(item["name"]): episode_key_for_rule(Path(str(item["name"])), rule)
        for item in planned
    }
    extra_names = {
        name for name, episode in episode_by_name.items()
        if episode is None and is_numbered_batch_extra(name)
    }
    episode_by_name = {
        name: episode for name, episode in episode_by_name.items() if episode is not None
    }

    collision_episodes = {
        int(keeper["episode"])
        for keeper in keepers
        if keeper.get("origin") == "existing"
    }
    batch_episodes = {int(value) for value in episode_by_name.values()}
    for entry in cleanup_entries(cleanup):
        episode = episode_key_for_rule(Path(str(entry["path"])), rule)
        if episode is not None and episode in batch_episodes:
            collision_episodes.add(int(episode))
    qbt_collision_winners = {
        name for name, episode in episode_by_name.items()
        if int(episode) in collision_episodes
        and keeper_by_episode[int(episode)].get("origin") == "qbt"
    }
    move_row = dict(row)
    move_row["batch_members"] = json.dumps(planned, separators=(",", ":"))
    qbt_receipts = apply_qbt_batch_move(
        client, move_row, info, verify_names=qbt_collision_winners,
    )
    qbt_receipt_by_name = {str(item["name"]): item for item in qbt_receipts}

    qbt_loser_paths: list[Path] = []
    for name, episode in episode_by_name.items():
        if keeper_by_episode[int(episode)].get("origin") != "existing":
            continue
        receipt = qbt_receipt_by_name.get(name)
        if receipt is None:
            raise ValueError(f"qB losing episode receipt is missing: {name}")
        path = Path(str(receipt["destination"]))
        if not path.is_file() or path.stat().st_size != int(receipt["size"]):
            raise OSError(f"qB losing episode changed after native move: {path}")
        qbt_loser_paths.append(path)
    removed_qbt = delete_cleanup_entries(
        cleanup_snapshot(qbt_loser_paths), client, receipts=removed_extras,
    )

    final_receipts: list[dict[str, Any]] = []
    for keeper in sorted(keepers, key=lambda item: int(item["episode"])):
        episode = int(keeper["episode"])
        if keeper.get("origin") == "qbt":
            member = next(
                item for item in planned if episode_by_name.get(str(item["name"])) == episode
            )
            receipt = qbt_receipt_by_name.get(str(member["name"]))
            if receipt is None:
                raise ValueError(f"verified qB winner receipt is missing for episode {episode}")
            final_receipts.append({
                "episode": episode,
                "origin": "qbt",
                "name": str(member["name"]),
                "path": receipt["destination"],
                "size": int(receipt["size"]),
                "sha256": receipt["sha256"],
            })
            continue

        source = Path(str(keeper["path"]))
        destination = Path(str(keeper["destination"]))
        if source.is_file():
            if destination.exists() and destination != source:
                raise OSError(f"mixed keeper destination became occupied: {destination}")
            if source != destination:
                destination.parent.mkdir(parents=True, exist_ok=True)
                source.rename(destination)
        elif not destination.is_file():
            raise OSError(f"mixed keeper disappeared from both planned paths: {source} -> {destination}")
        if (
            not destination.is_file()
            or destination.stat().st_size != int(keeper["size"])
            or sha256_file(destination) != keeper["sha256"]
        ):
            raise OSError(f"moved existing keeper byte-hash verification failed: {destination}")
        final_receipts.append({
            "episode": episode,
            "origin": "existing",
            "name": str(keeper["name"]),
            "path": str(destination),
            "size": int(keeper["size"]),
            "sha256": str(keeper["sha256"]),
        })

    for name in sorted(extra_names, key=str.casefold):
        receipt = qbt_receipt_by_name.get(name)
        if receipt is None:
            raise ValueError(f"verified qB extra receipt is missing: {name}")
        final_receipts.append({
            "origin": "qbt_extra",
            "name": name,
            "path": receipt["destination"],
            "size": int(receipt["size"]),
            "sha256": receipt["sha256"],
        })

    flattened = flatten_mixed_qbt_keepers(client, destination_dir, final_receipts, row["hash"])
    for receipt in final_receipts:
        path = Path(str(receipt["path"]))
        if receipt.get("sha256") and sha256_file(path) != receipt["sha256"]:
            raise OSError(f"final mixed keeper playback/hash verification failed: {path}")
    removed_partfile = remove_qbt_hash_partfile(
        client, row, json.dumps(partfile_items, separators=(",", ":")),
    )
    removed_existing = delete_cleanup_entries(ordinary_cleanup, client, receipts=removed_extras)
    if row.get("merge_sources"):
        apply_merge_items("", row["merge_sources"])
    if rule.key == "robot_girls_z_s01_grouped_batch" and any(
        Path(item).exists() for item in filter(None, row.get("merge_sources", "").split(";"))
    ):
        raise OSError("Robot Girls Z staging directory contains an unplanned leftover after merge")
    if any(Path(path).exists() for path in cleanup_dirs):
        raise OSError("planned mixed batch alias directories remain after consolidation")
    print(
        f"MIXED_QBT_BATCH\t{row['hash']}\tkeepers={len(final_receipts)}"
        f"\tqbt_duplicates_removed={len(removed_qbt)}\texisting_duplicates_removed={len(removed_existing)}"
        f"\tqbt_wrappers_flattened={flattened}\tqbt_partfiles_removed={removed_partfile}",
        flush=True,
    )
    return final_receipts


def media_file_identity(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def media_file_matches_identity(path: Path, identity: dict[str, Any]) -> bool:
    try:
        current = media_file_identity(path)
    except OSError:
        return False
    return all(current.get(key) == identity.get(key) for key in ("device", "inode", "size", "mtime_ns"))


def apply_qbt_batch_duplicate(
    client: QbtClient, row: dict[str, str], info: dict[str, Any], pins: PinnedPaths | None = None,
    *, removed_extras: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    torrent_hash = row["hash"]
    destination_dir = Path(row["destination_dir"])
    planned = json.loads(row.get("batch_members") or "[]")
    keepers = json.loads(row.get("batch_keeper_plan") or "[]")
    if not planned or not keepers or len(planned) != len(keepers):
        raise ValueError("qB batch duplicate keeper plan is incomplete")
    sources = {Path(m["source"]).resolve() for m in planned}
    if any(Path(k["path"]).resolve() in sources for k in keepers):
        raise ValueError("qB batch cannot be its own keeper")
    stamp = os.environ.get("QBT_BATCH_REVIEW")
    review_required = (stamp or any(k.get("require_remux_review") for k in keepers)
                       or has_state(STATE_DIR / (torrent_hash + ".evidence-v1")))
    if review_required and (not stamp or pins is None):
        raise ValueError("reviewed batch requires QBT_BATCH_REVIEW and mounted paths")

    current = qbt_batch_manifest(client, info, destination_dir)
    keys = ("name", "source", "destination", "size")
    if [{key: item[key] for key in keys} for item in current] != [
        {key: item[key] for key in keys} for item in planned
    ]:
        raise ValueError("qB batch member layout changed since the duplicate plan")

    source = Path(str(planned[0]["source"]))
    rule = rule_for(client, info, source)
    if rule is None or rule.kind not in {"anime_batch", "anime_episode", "live_action_episode"}:
        raise ValueError("qB batch duplicate no longer maps to its planned title and season")
    rule = expand_manual_rule_aliases(rule)
    planned_episodes = {
        episode_key_for_rule(Path(str(item["name"])), rule) for item in planned
    }
    keeper_by_episode = {int(item["episode"]): item for item in keepers}
    if None in planned_episodes or planned_episodes != set(keeper_by_episode):
        raise ValueError("qB batch keeper episodes do not match its exact member manifest")
    if len(keeper_by_episode) != len(keepers):
        raise ValueError("qB batch keeper plan repeats an episode")

    other_managed = current_qbt_paths(client, exclude_hash=torrent_hash)
    keeper_receipts: list[dict[str, Any]] = []
    for index, keeper in enumerate(sorted(keepers, key=lambda item: int(item["episode"])), 1):
        path = Path(str(keeper["path"]))
        size = int(keeper["size"])
        if not path.is_file() or path.stat().st_size != size:
            raise ValueError(f"verified batch keeper is missing or changed: {path}")
        if any(path_under(managed, path) or path_under(path, managed) for managed in other_managed):
            raise ValueError(f"verified batch keeper is still managed by another qB torrent: {path}")
        identity = media_file_identity(path)
        print(f"BATCH KEEPER IDENTITY CHECK [{index}/{len(keepers)}] {path}", flush=True)
        keeper_receipts.append({
            "episode": int(keeper["episode"]),
            "path": str(path),
            "size": size,
            "file_identity": identity,
        })

    cleanup = row.get("cleanup_extras", "[]")
    extras = verify_cleanup_entries(cleanup, current_qbt_paths(client))
    extra_paths = {Path(str(entry["path"])).resolve() for entry in extras}
    cleanup_dirs = json.loads(row.get("batch_cleanup_dirs") or "[]")
    if not isinstance(cleanup_dirs, list) or any(not isinstance(item, str) for item in cleanup_dirs):
        raise ValueError("qB batch cleanup-directory plan is invalid")
    merge_roots = [Path(item) for item in filter(None, row.get("merge_sources", "").split(";"))]
    for directory_text in cleanup_dirs:
        directory = Path(directory_text)
        if (
            not directory.is_absolute()
            or directory.is_symlink()
            or not directory.is_dir()
            or not any(path_under(directory, root) for root in merge_roots)
        ):
            raise ValueError(f"batch cleanup directory is missing or outside planned aliases: {directory}")
        descendants = list(directory.rglob("*"))
        if any(path.is_symlink() for path in descendants):
            raise ValueError(f"batch cleanup directory contains a symlink: {directory}")
        directory_files = {path.resolve() for path in descendants if path.is_file()}
        if not directory_files.issubset(extra_paths):
            raise ValueError(f"batch cleanup directory contains unplanned files: {directory}")

    rename_from = Path(row["rename_from"]) if row.get("rename_from") else None
    if rename_from is not None:
        if (
            not rename_from.is_absolute()
            or rename_from.is_symlink()
            or not rename_from.is_dir()
            or destination_dir.exists()
            or any(not path_under(Path(receipt["path"]), rename_from) for receipt in keeper_receipts)
            or any(path_under(managed, rename_from) for managed in other_managed)
        ):
            raise ValueError(f"planned keeper directory cannot be safely renamed: {rename_from}")

    if review_required:
        from batch_evidence import require_review
        require_review(client, row, keeper_receipts, stamp, pins)
    client.delete(torrent_hash, True)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not qbt_has_hash(client, torrent_hash) and all(
            not Path(str(member["source"])).exists() for member in planned
        ):
            break
        time.sleep(1)
    if qbt_has_hash(client, torrent_hash) or any(
        Path(str(member["source"])).exists() for member in planned
    ):
        raise QbtError("qB batch duplicate deletion did not remove the exact torrent members")

    remove_empty_qbt_source_dirs(info, client)
    delete_cleanup_entries(cleanup, client, receipts=removed_extras)
    for directory_text in cleanup_dirs:
        directory = Path(directory_text)
        if directory.exists():
            directory.rmdir()

    if rename_from is not None:
        rename_from.rename(destination_dir)
        for receipt in keeper_receipts:
            old_path = Path(receipt["path"])
            receipt["path"] = str(destination_dir / old_path.relative_to(rename_from))

    for receipt in keeper_receipts:
        path = Path(str(receipt["path"]))
        if not media_file_matches_identity(path, receipt["file_identity"]):
            raise OSError(f"batch keeper identity changed after duplicate removal: {path}")
    return keeper_receipts


def order_apply_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Process qB duplicates before any planned action removes their keeper file."""
    managed_sources = {
        str(Path(row["source"]))
        for row in rows
        if row.get("action") in {"move_remove_qbt", "delete_qbt_duplicate"} and row.get("source")
    }
    indexed = list(enumerate(rows))
    indexed.sort(
        key=lambda item: (
            0
            if item[1].get("action") == "delete_qbt_duplicate"
            and item[1].get("cleanup_path") in managed_sources
            and item[1].get("cleanup_path") != item[1].get("source")
            else 1,
            item[0],
        )
    )
    return [row for _, row in indexed]


def remove_western_alias_duplicate(client, pins, row, info, source: Path, keeper: Path) -> None:
    """Never ask qB to delete through a mutable Downloads link."""
    stage = ws_root_for(source)
    physical = stage / source.name
    digest = row["hash"]
    size = int(row["source_size"])
    keep_size = int(row["cleanup_size"])
    keeper_in_scope = keeper.parent.parent == stage
    if keeper.parent.parent == ANIME_STAGING:
        rule = rule_for(None, info, source)
        keeper_in_scope = bool(
            rule and rule.kind == "anime_episode" and rule.root == ANIME_STAGING
            and rule.season and (rule.season, rule.episode) == parse_season_episode(keeper.name)
            and re.fullmatch(re.escape(rule.display) + rf" S{rule.season:02} \[[-,\d]+of(?:_|\d+E)w\d+\](?:=check)?",
                             keeper.parent.name)
        )
    if (source.parent != WESTERN_DOWNLOAD_ALIAS or not keeper_in_scope
            or not re.fullmatch(r".+\.S\d+E\d+\.(?:.+\.)?1080p\.HEVC\.x265-MeGusta\[EZTVx\.to\]\.mkv", source.name)
            or keeper.name != source.name.replace(".1080p.", ".720p.")
            or not 0 < keep_size < size or row.get("merge_plan") or row.get("merge_sources")
            or cleanup_entries(row.get("cleanup_extras", "[]"))
            or info.get("save_path") != str(source.parent) or info.get("content_path") != str(source)
            or len(client.files(digest)) != 1
            or not qbt_single_video_path_matches(client, digest, Path(source.name), size)):
        raise ValueError("not an exact single-file Western staging duplicate")

    pinned_source = pins.resolve(physical)
    pinned_keeper = pins.resolve(keeper)

    def snapshot():
        pins.recheck()
        if (not source.parent.is_symlink() or source.parent.readlink() != stage
                or source.resolve(strict=True) != physical or keeper.resolve(strict=True) != keeper):
            raise ValueError("Western staging link or keeper changed")
        identities = []
        for path, pinned, expected in ((physical, pinned_source, size), (keeper, pinned_keeper, keep_size)):
            stat = pinned.stat()
            if (pinned.resolve(strict=True) != path or not pinned.is_file()
                    or stat.st_size != expected or stat.st_nlink != 1):
                raise ValueError("Western staging identity or size changed")
            identities.append((stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns))
        return identities

    def check_owners():
        for path in current_qbt_paths(client, exclude_hash=digest):
            if path.name == source.name and same_file_identity(path, physical):
                raise ValueError("another qB record owns the Western staging file")

    before = snapshot()
    verify_duplicate_keeper_cached(keeper)
    check_owners()
    if snapshot() != before:
        raise ValueError("Western staging files changed before detach")
    client.delete(digest, False)
    for _ in range(30):
        if not qbt_has_hash(client, digest):
            break
        time.sleep(1)
    else:
        raise ValueError("qB detach not verified; duplicate retained")
    check_owners()
    if snapshot() != before:
        raise ValueError("Western staging files changed after detach; duplicate retained")
    pinned_source.unlink()
    if pins:
        pins.recheck()
    if physical.exists() or source.exists() or keeper.stat().st_size != keep_size:
        raise ValueError("Western staging removal verification failed")


def merge_plan_is_complete(row: dict[str, str]) -> bool:
    plan = str(row.get("merge_plan") or "")
    if not plan:
        return False
    for item in filter(None, plan.split("|")):
        mode, source_text, destination_text = item.split("=>", 2)
        source, destination = Path(source_text), Path(destination_text)
        if mode == "move":
            if source.exists() or not destination.is_file():
                return False
            if source == Path(str(row.get("source") or "")) and (
                destination.stat().st_size != int(row.get("source_size") or 0)
            ):
                return False
        elif mode == "delete":
            if source.exists() or not destination.is_file():
                return False
        else:
            return False
    return True


def finish_qbt_merge(
    client: QbtClient, row: dict[str, str], pins: PinnedPaths | None,
    *, removed_extras: list[dict[str, Any]] | None = None,
) -> list[Path]:
    torrent_hash = row["hash"]
    destination = Path(row["destination"])
    deadline = time.monotonic() + 30
    while True:
        info = qbt_info_by_hash(client, torrent_hash)
        if info is None or not complete(info):
            raise QbtError("qB merge owner is no longer present and complete")
        current = source_for(client, info)
        if current == destination and qbt_single_video_matches(
            client, torrent_hash, destination, int(row["source_size"]),
        ):
            break
        if time.monotonic() >= deadline:
            raise ValueError(
                "qB moved episode did not converge to the exact planned destination "
                f"within 30s (observed {current or 'unresolved'})"
            )
        time.sleep(1)
    other_managed = current_qbt_paths(client, exclude_hash=torrent_hash)
    merge_roots = [Path(value) for value in filter(None, row.get("merge_sources", "").split(";"))]
    if any(path_under(path, root) for path in other_managed for root in merge_roots):
        raise ValueError("another qB item still owns the planned merge source")
    cleanup_roots = [Path(row["rename_from"])] if row.get("rename_from") else []
    cleanup_roots.extend(merge_roots)
    cleanup_extras = rebase_merge_cleanup_snapshot(
        row.get("cleanup_extras", "[]"), cleanup_roots, destination.parent, allow_missing=True,
    )
    resolved_cleanup = cleanup_entries(cleanup_extras)
    cleanup_paths = [Path(str(entry["path"])) for entry in resolved_cleanup]
    merge_plan = exclude_merge_cleanup_items(row.get("merge_plan", ""), cleanup_extras)
    apply_merge_items(merge_plan, row.get("merge_sources", ""), pins)
    remaining_cleanup = []
    for entry in resolved_cleanup:
        path = Path(str(entry["path"]))
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"reviewed cleanup target is not a regular file: {path}")
        if path.is_file():
            remaining_cleanup.append(entry)
    delete_cleanup_entries(
        json.dumps(remaining_cleanup, separators=(",", ":")), client, receipts=removed_extras,
    )
    if any(path.exists() or path.is_symlink() for path in cleanup_paths):
        raise OSError("reviewed cleanup target remains after merge")
    apply_merge_items("", row.get("merge_sources", ""), pins)
    cleanup = Path(row["cleanup_path"]) if row.get("cleanup_path") else None
    if cleanup and cleanup.exists():
        if cleanup.stat().st_size != int(row.get("cleanup_size") or -1):
            raise ValueError("preferred duplicate size changed; left it in place")
        if any(path_under(path, cleanup) for path in current_qbt_paths(client)):
            raise ValueError("preferred duplicate is qB-managed; left it in place")
        cleanup.unlink()
        if removed_extras is not None:
            removed_extras.append({"path": str(cleanup), "size": int(row.get("cleanup_size") or 0), "sha256": ""})
    if not merge_plan_is_complete(dict(row, merge_plan=merge_plan)):
        raise OSError("planned merge did not verify; qB record retained")
    if any(Path(path).exists() for path in merge_roots):
        raise OSError("planned merge left files in a source directory; qB record retained")
    if pins:
        pins.recheck()
    client.delete(torrent_hash, False)
    for _ in range(30):
        if not qbt_has_hash(client, torrent_hash):
            break
        time.sleep(1)
    if qbt_has_hash(client, torrent_hash):
        raise QbtError("qB record-only removal after verified merge did not complete")
    if not destination.is_file() or destination.stat().st_size != int(row["source_size"]):
        raise OSError("qB record removed but its retained episode failed final path/size verification")
    return cleanup_paths


def check_season_rename_members(folder: Path, row: dict[str, str], rule: Rule) -> None:
    """Allow existing episodes of this exact season, but reject foreign files."""
    planned = set()
    for item in filter(None, row.get("merge_plan", "").split("|")):
        mode, source, destination = item.split("=>", 2)
        if mode not in {"move", "delete"} or not source or not destination:
            raise ValueError("invalid season merge member")
        planned.add(Path(source))
    planned.update(Path(entry["path"]) for entry in cleanup_entries(row.get("cleanup_extras", "[]")))
    if row.get("cleanup_path"):
        planned.add(Path(row["cleanup_path"]))
    pending = [folder]
    while pending:
        directory = pending.pop()
        if directory.is_symlink():
            raise ValueError(f"unplanned symlink in season rename: {directory}")
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif not entry.is_file(follow_symlinks=False):
                    raise ValueError(f"unplanned file in season rename: {path}")
                elif path not in planned and not (
                    path.suffix.lower() in VIDEO_EXTENSIONS
                    and merge_member_matches_rule(path, rule)
                    and episode_key_for_rule(path, rule) is not None
                ):
                    raise ValueError(f"unplanned file in season rename: {path}")


def should_rename_season_directory(destination_dir: Path, merge_plan: str) -> bool:
    """Never rename a populated season onto an occupied target directory."""
    if not destination_dir.exists():
        return True
    if destination_dir.is_symlink() or not destination_dir.is_dir():
        raise ValueError(f"planned season target is not a real directory: {destination_dir}")
    if merge_plan:
        return False
    raise ValueError(f"planned season target appeared without an exact file merge plan: {destination_dir}")


def verify_duplicate_keeper_cached(path: Path) -> None:
    """Reject known bad keepers without starting a decode during duplicate cleanup."""
    try:
        verify_media_integrity(path, cache_only=True)
    except ValueError as exc:
        if str(exc).startswith("No matching full-decode receipt:"):
            return
        raise


def verify_pinned_file(pins: PinnedPaths, path: Path, expected_size: int) -> None:
    """Verify the pinned descriptor and caller path still name the same file."""
    pinned = pins.resolve(path)
    try:
        same_file = os.path.samefile(pinned, path)
        actual_size = pinned.stat().st_size
    except OSError as exc:
        raise ValueError(f"pinned file is unavailable: {path}") from exc
    if not same_file:
        raise ValueError(f"path does not resolve to the pinned file: {path}")
    if actual_size != expected_size:
        raise ValueError(f"pinned file size changed: {path}")


def apply_rows(client: QbtClient, rows: list[dict[str, str]], *,
               pins: PinnedPaths | None = None) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    eligible = order_apply_rows([row for row in rows if row.get("status") == "apply"])
    for index, row in enumerate(eligible, 1):
        result = dict(row)
        result["result"] = "error"
        result["detail"] = ""
        removed_extras: list[dict[str, Any]] = []
        torrent_hash = row["hash"]
        source = Path(row["source"]) if row.get("source") else None
        try:
            hold = review_holds().get(torrent_hash.lower())
            if hold:
                raise ValueError("review required: " + hold)
            if source and source.name.lower().startswith("miraculous"):
                rule = rule_for(client, {"name": source.stem}, source)
                same_release = (
                    row.get("action") == "delete_qbt_duplicate"
                    and same_story_release(source, Path(row.get("cleanup_path", "")))
                )
                if rule and mixed_story_order(rule) and (
                    not same_release and (row.get("action") != "move_remove_qbt" or row.get("cleanup_path"))
                    or row.get("rename_from") or row.get("merge_sources") or row.get("merge_plan")
                    or row.get("cleanup_extras") not in (None, "", "[]")
                ):
                    raise ValueError("review required: mixed episode orders need story verification")
            mount_paths = row_media_paths([row])
            if MEDIA_MOUNT_PREFLIGHT_ACTIVE and mount_paths:
                preflight_media_paths(mount_paths, True)
            info = qbt_info_by_hash(client, torrent_hash)
            if info is None:
                if row.get("action") == "move_remove_qbt" and row.get("merge_plan"):
                    if merge_plan_is_complete(row) and not any(
                        Path(str(entry["path"])).exists()
                        for entry in cleanup_entries(row.get("cleanup_extras", "[]"))
                    ):
                        result["result"] = "moved_and_qbt_removed"
                        result["detail"] = "recovered a fully verified merge after the exact qB record was already detached"
                        results.append(result)
                        continue
                    result["detail"] = "qB owner is absent before the planned merge has a complete verified result"
                    results.append(result)
                    continue
                result["result"] = "already_absent"
                result["detail"] = "qB hash was already absent; no filesystem mutation performed"
                results.append(result)
                continue
            if not complete(info):
                result["detail"] = "torrent is no longer complete"
                results.append(result)
                continue
            retiring = [Path(value) for value in (row.get("rename_from"), *row.get("merge_sources", "").split(";"))
                        if value]
            if retiring:
                for saved in pending_save_dirs(client.info()):
                    if any(saved.is_relative_to(folder) for folder in retiring):
                        raise ValueError(f"pending qB destination would be displaced: {saved}")
            if row.get("action") == "delete_rss_installer":
                if (source is None or not confirmed_rss_installer(
                        client, info, source, int(row["source_size"]))):
                    raise ValueError("RSS origin or reviewed ZIP metadata changed")
                if any(other.get("hash") != torrent_hash and other.get("content_path") == str(source)
                       for other in client.info()):
                    raise ValueError("another torrent owns the archive")
                client.delete(torrent_hash, True)
                for _ in range(30):
                    if not qbt_has_hash(client, torrent_hash) and not source.exists():
                        break
                    time.sleep(1)
                else:
                    raise ValueError("RSS ZIP removal not confirmed")
                result.update(result="deleted_qbt_and_file", detail="removed suspicious RSS ZIP")
                results.append(result)
                continue
            current_source = source_for(client, info)
            if current_source is None and source is not None:
                recorded_content = Path(str(info.get("content_path") or ""))
                if recorded_content.is_absolute() and recorded_content == source:
                    current_source = recorded_content
            if source is None or current_source is None:
                result["detail"] = "source content is unresolved at apply time"
                results.append(result)
                continue
            if current_source != source:
                destination = Path(str(row.get("destination") or ""))
                if (row.get("action") == "move_remove_qbt" and row.get("merge_plan")
                        and current_source == destination and destination.is_file()
                        and destination.stat().st_size == int(row.get("source_size") or 0)):
                    try:
                        resolved_extras = finish_qbt_merge(
                            client, row, pins, removed_extras=removed_extras,
                        )
                    except (OSError, QbtError, ValueError) as exc:
                        result["detail"] = f"resumed qB-owned merge; retained record: {exc}"
                    else:
                        result["result"] = "moved_and_qbt_removed"
                        result["detail"] = f"resumed exact qB move, verified merge, and detached record; resolved {len(resolved_extras)} cleanup target(s)"
                    results.append(result)
                    continue
                result["detail"] = f"source changed since plan: {current_source}"
                results.append(result)
                continue
            planned_size = int(row.get("source_size") or 0)
            if not current_source.exists():
                destination = Path(row.get("destination") or "")
                destination_dir = Path(row.get("destination_dir") or "")
                rename_from = Path(row.get("rename_from") or "")
                if (
                    row.get("action") == "move_remove_qbt"
                    and rename_from.is_absolute()
                    and not rename_from.exists()
                    and destination.parent == destination_dir
                    and destination.is_file()
                    and destination.stat().st_size == planned_size
                    and qbt_single_video_matches(client, torrent_hash, destination, planned_size)
                ):
                    client.delete(torrent_hash, False)
                    removed = False
                    for _ in range(30):
                        if not qbt_has_hash(client, torrent_hash):
                            removed = True
                            break
                        time.sleep(1)
                    if (
                        removed
                        and destination.is_file()
                        and destination.stat().st_size == planned_size
                    ):
                        result["result"] = "moved_and_qbt_removed"
                        result["detail"] = (
                            "recognized the exact planned file after its parent directory rename; "
                            "removed stale qB record with deleteFiles=false; qB path and size match the completed torrent"
                        )
                    else:
                        result["detail"] = (
                            "qB record cleanup after directory rename did not verify; "
                            "the retained destination file was not deleted"
                        )
                    results.append(result)
                    continue
                result["detail"] = "source content is missing or unresolved at apply time"
                results.append(result)
                continue
            if current_source.stat().st_size != planned_size:
                result["detail"] = "source size changed since plan"
                results.append(result)
                continue

            if (
                row["action"] == "delete_qbt_duplicate"
                and row.get("batch_keeper_plan") not in (None, "", "[]")
            ):
                receipts = apply_qbt_batch_duplicate(
                    client, row, info, pins, removed_extras=removed_extras,
                )
                result["member_receipts"] = json.dumps(receipts, separators=(",", ":"))
                result["result"] = "deleted_qbt_batch_duplicate"
                result["detail"] = (
                    f"removed the qB batch with deleteFiles=true after verifying {len(receipts)} "
                    "preferred keepers; deleted only frozen duplicate files and removed empty alias folders"
                )
                results.append(result)
                continue

            if row["action"] == "delete_qbt_duplicate":
                keeper = Path(row.get("cleanup_path") or "")
                if not keeper.is_file() or keeper.stat().st_size != int(row.get("cleanup_size") or -1):
                    result["detail"] = "verified keeper is missing or changed; duplicate retained"
                    results.append(result)
                    continue
                if pins is not None and current_source.parent == WESTERN_DOWNLOAD_ALIAS:
                    try:
                        remove_western_alias_duplicate(client, pins, row, info, current_source, keeper)
                    except Exception as exc:
                        result["detail"] = f"Western staging cleanup failed: {exc}"
                    else:
                        result["result"] = "deleted_qbt_and_file"
                        result["removed_extras"] = json.dumps([{
                            "path": str(ws_root_for(current_source) / current_source.name),
                            "size": int(row.get("source_size") or 0), "sha256": "",
                        }], separators=(",", ":"))
                        result["detail"] = "detached exact qB record and removed verified duplicate through Western mount pin"
                    results.append(result)
                    continue
                try:
                    verify_duplicate_keeper_cached(keeper)
                    verify_cleanup_entries(row.get("cleanup_extras", "[]"), current_qbt_paths(client))
                except Exception as exc:
                    result["detail"] = f"keeper playability check failed; duplicate retained: {exc}"
                    results.append(result)
                    continue
                if same_file_identity(current_source, keeper):
                    client.delete(torrent_hash, False)
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and qbt_has_hash(client, torrent_hash):
                        time.sleep(1)
                    if qbt_has_hash(client, torrent_hash) or not same_file_identity(current_source, keeper):
                        result["detail"] = (
                            "same-file qB record cleanup did not verify; retained media was not deleted"
                        )
                        results.append(result)
                        continue
                    deleted_extras = delete_cleanup_entries(row.get("cleanup_extras", "[]"), client, receipts=removed_extras)
                    result["result"] = "removed_qbt_record_retained_file"
                    result["detail"] = (
                        "qB source and preferred keeper are the same physical file; removed only the qB record "
                        f"with deleteFiles=false and verified {len(deleted_extras)} separate duplicate(s)"
                    )
                    results.append(result)
                    continue
                merge_plan = row.get("merge_plan", "")
                merge_sources = row.get("merge_sources", "")
                if merge_plan:
                    managed_paths = current_qbt_paths(client)
                    managed_merge_source = next((
                        root
                        for root in filter(None, merge_sources.split(";"))
                        if any(path_under(path, Path(root)) for path in managed_paths)
                    ), None)
                    if managed_merge_source is not None:
                        result["detail"] = f"planned merge source is qB-managed at apply time: {managed_merge_source}"
                        results.append(result)
                        continue
                    apply_merge_items(merge_plan, merge_sources)
                    deleted_extras = delete_cleanup_entries(row.get("cleanup_extras", "[]"), client, receipts=removed_extras)
                    if merge_sources:
                        apply_merge_items("", merge_sources)
                    merge_verified = True
                    for item in filter(None, merge_plan.split("|")):
                        _, source_text, destination_text = item.split("=>", 2)
                        merge_verified = merge_verified and (
                            not Path(source_text).exists() and Path(destination_text).is_file()
                        )
                    if not merge_verified:
                        result["detail"] = "planned season-folder merge did not verify; qB duplicate retained"
                        results.append(result)
                        continue
                if pins is not None:
                    pins.recheck()
                    for path, field in ((current_source, "source_size"), (keeper, "cleanup_size")):
                        verify_pinned_file(pins, path, int(row[field]))
                    pins.recheck()
                client.delete(torrent_hash, True)
                removed = False
                for _ in range(30):
                    record_present = qbt_has_hash(client, torrent_hash)
                    if not current_source.exists() and not record_present:
                        removed = True
                        break
                    time.sleep(1)
                if not removed:
                    result["detail"] = "delete verification failed"
                    results.append(result)
                    continue
                if merge_plan:
                    result["result"] = "deleted_qbt_duplicate_and_merged"
                    result["detail"] = (
                        f"exact qB duplicate removed; merged {row['merge_count']} planned season file(s) "
                        f"and removed {len(deleted_extras)} verified duplicate(s)"
                    )
                else:
                    deleted_extras = delete_cleanup_entries(row.get("cleanup_extras", "[]"), client, receipts=removed_extras)
                    result["result"] = "deleted_qbt_and_file"
                    result["detail"] = (
                        f"exact planned duplicate removed with qB deleteFiles=true; "
                        f"{len(deleted_extras)} larger library duplicate(s) removed"
                    )
                results.append(result)
                continue

            if row["action"] == "merge_qbt_collision":
                collision_operations = apply_qbt_collision_merge(client, row)
                result["index_operations"] = json.dumps(
                    collision_operations, separators=(",", ":"),
                )
                result["result"] = "merged_qbt_collision"
                result["detail"] = "qB-native staging verified, record removed without deleting files, then collision members merged"
                results.append(result)
                continue

            if row["action"] == "merge_qbt_batch":
                member_receipts = apply_qbt_batch_mixed(
                    client, row, info, removed_extras=removed_extras,
                )
                result["member_receipts"] = json.dumps(member_receipts, separators=(",", ":"))
                result["result"] = "merged_qbt_batch_and_qbt_removed"
                result["detail"] = (
                    f"qB native move verified; retained {len(member_receipts)} per-episode keepers, "
                    "removed exact verified duplicates, and removed empty alias directories"
                )
                results.append(result)
                continue

            if row.get("batch_members") and row["batch_members"] != "[]":
                member_receipts = apply_qbt_batch_move(client, row, info)
                result["member_receipts"] = json.dumps(member_receipts, separators=(",", ":"))
                deleted_extras = delete_cleanup_entries(
                    row.get("cleanup_extras", "[]"), client, receipts=removed_extras,
                )
                if row.get("merge_sources"):
                    apply_merge_items("", row["merge_sources"])
                if any(Path(path).exists() for path in json.loads(row.get("batch_cleanup_dirs") or "[]")):
                    raise OSError("planned batch alias directories were not emptied after duplicate removal")
                result["result"] = "moved_and_qbt_removed"
                result["detail"] = (
                    f"qB native batch move path/size-verified for {len(member_receipts)} members; "
                    "qB's completed-torrent piece verification is trusted; "
                    "full decode is reserved for actual episode collisions; "
                    f"removed {len(deleted_extras)} hash-frozen duplicate(s) and empty alias directories"
                )
                results.append(result)
                continue

            destination_dir = Path(row["destination_dir"])
            destination = Path(row["destination"])
            rename_from = Path(row["rename_from"]) if row.get("rename_from") else None
            qbt_source_in_primary = bool(rename_from and path_under(current_source, rename_from))
            if rename_from and rename_from.exists():
                all_paths = current_qbt_paths(client, exclude_hash=torrent_hash)
                if any(path_under(path, rename_from) for path in all_paths):
                    result["detail"] = "existing destination directory is still qB-managed"
                    results.append(result)
                    continue
                if not qbt_source_in_primary:
                    rename_rule = rule_for(client, info, current_source)
                    if rename_rule is None:
                        raise ValueError("season rename lost its title/season route at apply time")
                    rename_rule = expand_manual_rule_aliases(rename_rule)
                    check_season_rename_members(rename_from, row, rename_rule)
                    destination_dir.parent.mkdir(parents=True, exist_ok=True)
                    if should_rename_season_directory(destination_dir, row.get("merge_plan", "")):
                        rename_from.rename(destination_dir)
            destination_dir.mkdir(parents=True, exist_ok=True)
            if destination.exists() and destination != current_source:
                result["detail"] = "destination filename exists at apply time"
                results.append(result)
                continue

            save_path = Path(str(info.get("save_path") or ""))
            if destination.parent == destination_dir:
                try:
                    source_relative = current_source.relative_to(save_path)
                except ValueError:
                    source_relative = Path(".")
                if source_relative.parent != Path("."):
                    if not qbt_single_video_path_matches(
                        client, torrent_hash, source_relative, planned_size,
                    ):
                        result["detail"] = (
                            "nested qB flatten refused; the exact single-video manifest changed"
                        )
                        results.append(result)
                        continue
                    client.rename_file(torrent_hash, str(source_relative), destination.name)
                    staged_video = save_path / destination.name
                    flattened = False
                    for _ in range(30):
                        time.sleep(1)
                        if (
                            not current_source.exists()
                            and staged_video.is_file()
                            and staged_video.stat().st_size == planned_size
                            and qbt_single_video_path_matches(
                                client, torrent_hash, Path(destination.name), planned_size,
                            )
                        ):
                            flattened = True
                            break
                    if not flattened:
                        result["detail"] = (
                            "qB renameFile did not verify; torrent record retained"
                        )
                        results.append(result)
                        continue
                    if destination_dir != save_path:
                        client.set_location(torrent_hash, destination_dir)
                        meter = MoveMeter([(destination, planned_size)])
                        relocated = False
                        for _ in range(30):
                            time.sleep(1)
                            current_info = qbt_info_by_hash(client, torrent_hash)
                            if (
                                current_info is not None
                                and Path(str(current_info.get("save_path") or "")) == destination_dir
                                and not staged_video.exists()
                                and destination.is_file()
                                and destination.stat().st_size == planned_size
                                and qbt_single_video_path_matches(
                                    client, torrent_hash, Path(destination.name), planned_size,
                                )
                            ):
                                relocated = True
                                break
                            meter.poll(destination_dir)
                        if not relocated:
                            result["detail"] = (
                                "qB flattened the exact file but its cross-volume setLocation did not verify; "
                                "torrent record retained"
                            )
                            results.append(result)
                            continue
                    client.delete(torrent_hash, False)
                    removed = False
                    for _ in range(30):
                        time.sleep(1)
                        if not qbt_has_hash(client, torrent_hash):
                            removed = True
                            break
                    if not removed:
                        result["detail"] = (
                            "qB file relocation verified, but record-only removal did not verify"
                        )
                        results.append(result)
                        continue
                    cleanup = row.get("cleanup_extras", "[]")
                    if cleanup != "[]" and destination_dir != save_path:
                        cleanup = rebase_cleanup_snapshot(cleanup, save_path, destination_dir)
                    deleted_extras = delete_cleanup_entries(cleanup, client, receipts=removed_extras)
                    screens = Path(str(info.get("content_path") or "")) / "Screens"
                    if any(path.parent == screens for path in deleted_extras) and screens.is_dir():
                        if not screens.is_symlink() and not any(screens.iterdir()):
                            remove_empty_source_directory(screens, current_qbt_paths(client), [save_path])
                    remove_empty_qbt_source_dirs(info, client)
                    if (
                        not destination.is_file()
                        or destination.stat().st_size != planned_size
                    ):
                        result["detail"] = (
                            "qB record removed, but the retained flattened file failed path/size verification"
                        )
                        results.append(result)
                        continue
                    result["result"] = "moved_and_qbt_removed"
                    result["detail"] = (
                        "qB renameFile flattened the exact single video and verified its path/size, "
                        "qB setLocation routed it if needed, then removed the record with deleteFiles=false; "
                        f"removed {len(deleted_extras)} frozen auxiliary file(s) and empty source dirs"
                    )
                    results.append(result)
                    continue

            print(f"[{index}/{len(eligible)}] qB move {current_source} -> {destination_dir}", flush=True)
            client.set_location(torrent_hash, destination_dir)
            meter = MoveMeter([(destination, planned_size)])
            moved = False
            for _ in range(30):
                time.sleep(1)
                if destination.exists():
                    observed = destination.stat()
                    if observed.st_size == planned_size:
                        moved = True
                        break
                    meter.sample(destination, planned_size, observed, time.monotonic())
                if not qbt_has_hash(client, torrent_hash):
                    break
            if not moved:
                result["detail"] = "qB move did not verify; torrent record retained"
                results.append(result)
                continue
            if row.get("merge_plan"):
                try:
                    resolved_extras = finish_qbt_merge(
                        client, row, pins, removed_extras=removed_extras,
                    )
                except (OSError, QbtError, ValueError) as exc:
                    result["detail"] = f"qB content moved; merge incomplete and record retained for resume: {exc}"
                else:
                    result["result"] = "moved_and_qbt_removed"
                    result["detail"] = (
                        f"qB move verified; cross-volume merge verified before record-only removal; "
                        f"resolved {len(resolved_extras)} cleanup target(s)"
                    )
                results.append(result)
                continue
            if cleanup_entries(row.get("cleanup_extras", "[]")):
                if not qbt_source_in_primary:
                    result["cleanup_extras"] = rebase_cleanup_snapshot(
                        row["cleanup_extras"], rename_from or save_path, destination_dir
                    )
                result["cleanup_extras"] = exclude_cleanup_keeper(
                    result.get("cleanup_extras", row["cleanup_extras"]), destination
                )
                verify_cleanup_entries(
                    result["cleanup_extras"],
                    current_qbt_paths(client, exclude_hash=torrent_hash),
                )
            client.delete(torrent_hash, False)
            removed = False
            for _ in range(30):
                if not qbt_has_hash(client, torrent_hash):
                    removed = True
                    break
                time.sleep(1)
            if not removed:
                result["detail"] = "qB record-only removal did not verify; retained files and cleanup extras"
                results.append(result)
                continue
            if row.get("merge_plan"):
                apply_merge_items(row["merge_plan"], row.get("merge_sources", ""))
            cleanup = Path(row["cleanup_path"]) if row.get("cleanup_path") else None
            if cleanup and cleanup.exists():
                if cleanup.stat().st_size != int(row.get("cleanup_size") or -1):
                    result["detail"] = "preferred duplicate size changed; left it in place"
                    results.append(result)
                    continue
                if any(path_under(path, cleanup) for path in current_qbt_paths(client)):
                    result["detail"] = "preferred duplicate is qB-managed; left it in place"
                    results.append(result)
                    continue
                cleanup.unlink()
                removed_extras.append({
                    "path": str(cleanup),
                    "size": int(row.get("cleanup_size") or 0),
                    "sha256": "",
                })
            deleted_extras = delete_cleanup_entries(
                result.get("cleanup_extras", row.get("cleanup_extras", "[]")), client, receipts=removed_extras
            )
            if row.get("merge_sources"):
                apply_merge_items("", row["merge_sources"])
            if not destination.exists() or destination.stat().st_size != planned_size:
                result["detail"] = "post-move or qB removal verification failed"
                results.append(result)
                continue
            result["result"] = "moved_and_qbt_removed"
            result["detail"] = (
                "qB setLocation path/size verified, then torrent removed with deleteFiles=false; "
                f"{len(deleted_extras)} planned duplicate/unneeded file(s) removed"
            )
        except (OSError, QbtError, ValueError) as exc:
            result["detail"] = str(exc)
        finally:
            # Indexer retains detail, not the plan. Report only successful unlinks,
            # including the completed subset if a later operation failed.
            if removed_extras:
                result["removed_extras"] = json.dumps(removed_extras, separators=(",", ":"))
                result["detail"] += "; removed_extras=" + json.dumps(removed_extras, separators=(",", ":"))
            elif "removed_extras" not in result:
                result["removed_extras"] = "[]"
        results.append(result)
        time.sleep(1)
    return results


def select_rows_for_hashes(
    rows: list[dict[str, str]], required: bool = False
) -> list[dict[str, str]]:
    raw = os.environ.get("QBT_SORT_HASHES", "").strip()
    selection_text = read_state_text(SELECTION) if not raw else None
    if not raw and selection_text is not None:
        raw = selection_text.strip()
        if raw.casefold().startswith("hash\n"):
            raw = raw.splitlines()[1].strip() if len(raw.splitlines()) > 1 else ""
    if not raw:
        if required:
            raise ValueError("QBT_SORT_HASHES is required for selected apply/verify")
        return rows
    requested = {item.strip().lower() for item in raw.split(",") if item.strip()}
    eligible = {
        row.get("hash", "").lower()
        for row in rows
        if row.get("status") == "apply" and row.get("hash")
    }
    unknown = requested - eligible
    if unknown:
        raise ValueError(
            "selected hashes are absent or not apply-eligible in the current plan: "
            + ",".join(sorted(unknown))
        )
    return [row for row in rows if row.get("hash", "").lower() in requested]


def recover_cleanup_rows(client: QbtClient, rows: list[dict[str, str]]) -> int:
    """Finish exact duplicate cleanup after a verified move removed its qB record."""
    if not has_state(RESULTS):
        raise ValueError(f"missing apply receipt: {RESULTS}")
    result_rows = read_rows(RESULTS)
    results_by_hash = {item.get("hash", "").lower(): item for item in result_rows}
    deleted_count = 0
    for row in rows:
        prior = results_by_hash.get(row.get("hash", "").lower())
        if not prior or prior.get("result") != "error" or not prior.get("detail", "").startswith(
            "cleanup target missing or size changed:"
        ):
            raise ValueError(f"no matching interrupted cleanup receipt for {row.get('qbt_name')}")
        torrent_hash = row["hash"]
        source = Path(row["source"])
        destination = Path(row["destination"])
        old_root = Path(row["rename_from"])
        if qbt_has_hash(client, torrent_hash):
            raise ValueError(f"qB record still exists; detached cleanup recovery refused: {torrent_hash}")
        if source.exists() or not destination.is_file() or destination.stat().st_size != int(row["source_size"]):
            raise ValueError(f"moved keeper is missing or changed: {destination}")
        expected_hash = str(prior.get("source_sha256") or "")
        if expected_hash:
            if sha256_file(destination) != expected_hash:
                raise ValueError(f"moved keeper byte hash changed: {destination}")
        else:
            verify_media_integrity(destination)
        rebased = rebase_cleanup_snapshot(
            row.get("cleanup_extras", "[]"), old_root, destination.parent, require_under_old=True
        )
        entries = verify_cleanup_entries(rebased, current_qbt_paths(client))
        removed = delete_cleanup_entries(rebased, client)
        if any(Path(str(entry["path"])).exists() for entry in entries):
            raise ValueError("one or more duplicate files remain after cleanup")
        prior["cleanup_extras"] = rebased
        prior["result"] = "moved_and_qbt_removed"
        prior["detail"] = (
            "resumed verified post-move cleanup; qB record absent; "
            f"{len(removed)} exact duplicate file(s) removed"
        )
        deleted_count += len(removed)
    write_results(RESULTS, result_rows)
    print(f"recovered_rows={len(rows)} deleted_duplicate_files={deleted_count}")
    return 0


def flatten_mixed_selected_rows(client: QbtClient, rows: list[dict[str, str]]) -> int:
    if not has_state(RESULTS):
        raise ValueError(f"missing apply receipt: {RESULTS}")
    result_rows = read_rows(RESULTS)
    results_by_hash = {item.get("hash", "").lower(): item for item in result_rows}
    flattened_count = 0
    for row in rows:
        prior = results_by_hash.get(row.get("hash", "").lower())
        if row.get("action") != "merge_qbt_batch" or not prior or prior.get("result") != "merged_qbt_batch_and_qbt_removed":
            raise ValueError(f"no successful mixed-batch receipt for {row.get('qbt_name')}")
        receipts = json.loads(prior.get("member_receipts") or "[]")
        flattened_count += flatten_mixed_qbt_keepers(
            client, Path(row["destination_dir"]), receipts, row["hash"],
        )
        prior["member_receipts"] = json.dumps(receipts, separators=(",", ":"))
        prior["detail"] = clean_text(prior.get("detail")) + f"; flattened {flattened_count} retained qB wrapper(s)"
    write_results(RESULTS, result_rows)
    print(f"flattened_mixed_qbt_rows={len(rows)} keeper_wrappers={flattened_count}")
    return 0


def verify_rows(client: QbtClient, rows: list[dict[str, str]], results: list[dict[str, str]] | None) -> int:
    failures = 0
    result_by_hash = {row.get("hash"): row for row in (results or [])}
    keeper_replacements: dict[str, str] = {}
    for result in results or []:
        if (
            result.get("result") == "moved_and_qbt_removed"
            and result.get("source") and result.get("destination")
        ):
            keeper_replacements[str(result["source"])] = str(result["destination"])
    for row in rows:
        result = result_by_hash.get(row.get("hash"), {})
        outcome = result.get("result")
        source = str(row.get("source") or "")
        cleanup_path = str(row.get("cleanup_path") or "")
        if (
            row.get("action") == "delete_qbt_duplicate"
            and outcome in {"deleted_qbt_and_file", "deleted_qbt_duplicate_and_merged"}
            and source and cleanup_path
        ):
            keeper_replacements[source] = cleanup_path
        if outcome == "deleted_qbt_duplicate_and_merged":
            for item in filter(None, row.get("merge_plan", "").split("|")):
                mode, merge_source, merge_destination = item.split("=>", 2)
                if mode == "move":
                    keeper_replacements[merge_source] = merge_destination

    def resolve_keeper_path(path: Path) -> Path:
        visited: set[str] = set()
        while not path.is_file():
            key = str(path)
            replacement = keeper_replacements.get(key)
            if not replacement or key in visited:
                break
            visited.add(key)
            path = Path(replacement)
        return path

    for row in rows:
        if row.get("status") != "apply":
            continue
        result = result_by_hash.get(row.get("hash"), {})
        action = row.get("action")
        source = Path(row["source"]) if row.get("source") else None
        destination = Path(row["destination"]) if row.get("destination") else None
        if action == "delete_rss_installer":
            ok = (source is not None and result.get("result") == "deleted_qbt_and_file"
                  and not source.exists() and not qbt_has_hash(client, row["hash"]))
        elif action == "delete_qbt_duplicate" and row.get("batch_keeper_plan") not in (None, "", "[]"):
            try:
                planned = json.loads(row.get("batch_members") or "[]")
                keepers = json.loads(row.get("batch_keeper_plan") or "[]")
                receipts = json.loads(result.get("member_receipts") or "[]")
                ok = (
                    bool(planned)
                    and len(keepers) == len(receipts)
                    and not qbt_has_hash(client, row["hash"])
                    and all(not Path(str(item["source"])).exists() for item in planned)
                )
                destination_dir = Path(row["destination_dir"])
                ok = ok and destination_dir.is_dir() and all(
                    path_under(Path(str(receipt["path"])), destination_dir) for receipt in receipts
                )
                receipt_by_episode = {int(item["episode"]): item for item in receipts}
                if set(receipt_by_episode) != {int(item["episode"]) for item in keepers}:
                    ok = False
                for receipt in receipts:
                    path = Path(str(receipt["path"]))
                    try:
                        if (
                            not path.is_file()
                            or path.stat().st_size != int(receipt["size"])
                            or (
                                receipt.get("file_identity")
                                and not media_file_matches_identity(path, receipt["file_identity"])
                            )
                            or (
                                receipt.get("sha256")
                                and not receipt.get("file_identity")
                                and sha256_file(path) != receipt.get("sha256")
                            )
                        ):
                            ok = False
                    except Exception:
                        ok = False
                ok = ok and all(
                    not Path(str(entry["path"])).exists()
                    for entry in cleanup_entries(result.get("cleanup_extras", row.get("cleanup_extras", "[]")))
                )
                ok = ok and all(
                    not Path(path).exists()
                    for path in json.loads(row.get("batch_cleanup_dirs") or "[]")
                )
                rename_from = Path(row["rename_from"]) if row.get("rename_from") else None
                if rename_from is not None:
                    ok = ok and not rename_from.exists() and Path(row["destination_dir"]).is_dir()
                if result.get("result") != "deleted_qbt_batch_duplicate":
                    ok = False
            except Exception:
                ok = False
        elif action == "merge_qbt_batch":
            try:
                planned = json.loads(row.get("batch_members") or "[]")
                keepers = json.loads(row.get("batch_keeper_plan") or "[]")
                receipts = json.loads(result.get("member_receipts") or "[]")
                episode_receipts = [item for item in receipts if "episode" in item]
                extra_receipts = [item for item in receipts if "episode" not in item]
                receipt_by_episode = {int(item["episode"]): item for item in episode_receipts}
                keeper_by_episode = {int(item["episode"]): item for item in keepers}
                qbt_episode_set = {
                    int(item["episode"]) for item in planned if item.get("episode") is not None
                }
                allowed_existing = set(json.loads(row.get("batch_existing_episodes") or "[]"))
                existing_only = set(keeper_by_episode) - qbt_episode_set
                planned_by_name = {str(item["name"]): item for item in planned}
                keeper_names = {str(item["name"]) for item in keepers}
                extra_names = set(planned_by_name) - keeper_names
                extra_receipt_by_name = {str(item.get("name") or ""): item for item in extra_receipts}
                qbt_loser_destinations = {
                    str(member["destination"])
                    for member in planned
                    if member.get("episode") is not None
                    and int(member["episode"]) in keeper_by_episode
                    and keeper_by_episode[int(member["episode"])].get("origin") == "existing"
                    and Path(str(member["destination"]))
                    != Path(str(keeper_by_episode[int(member["episode"])].get("destination") or ""))
                }
                ok = (
                    bool(planned)
                    and len(receipts) == len(keepers) + len(extra_names)
                    and set(receipt_by_episode) == set(keeper_by_episode)
                    and existing_only == allowed_existing
                    and all(keeper_by_episode[episode].get("origin") == "existing"
                            for episode in existing_only)
                    and all(is_numbered_batch_extra(name) for name in extra_names)
                    and set(extra_receipt_by_name) == extra_names
                    and not qbt_has_hash(client, row["hash"])
                    and all(not Path(str(member["source"])).exists() for member in planned)
                    and all(not Path(path).exists() for path in qbt_loser_destinations)
                )
                for episode, keeper in keeper_by_episode.items():
                    receipt = receipt_by_episode.get(episode, {})
                    expected = (
                        Path(str(planned_by_name[str(keeper["name"])]["destination"]))
                        if keeper.get("origin") == "qbt"
                        else Path(str(keeper.get("destination") or ""))
                    )
                    path = Path(str(receipt.get("path") or ""))
                    flat_expected = Path(row["destination_dir"]) / expected.name
                    valid_path = path == expected or (
                        keeper.get("origin") == "qbt" and path == flat_expected
                    )
                    if (
                        not valid_path
                        or not path.is_file()
                        or path.stat().st_size != int(keeper.get("size") or -1)
                        or (
                            receipt.get("sha256")
                            and sha256_file(path) != receipt.get("sha256")
                        )
                    ):
                        ok = False
                    if (
                        keeper.get("origin") == "qbt"
                        and expected.parent != Path(row["destination_dir"])
                        and path == flat_expected
                        and expected.parent.exists()
                    ):
                        ok = False
                for name in extra_names:
                    item = planned_by_name[name]
                    receipt = extra_receipt_by_name.get(name, {})
                    path = Path(str(receipt.get("path") or ""))
                    expected = Path(str(item["destination"]))
                    if (
                        path != expected
                        or not path.is_file()
                        or path.stat().st_size != int(item.get("size") or -1)
                        or int(receipt.get("size") or -1) != int(item.get("size") or -1)
                        or (
                            receipt.get("sha256")
                            and sha256_file(path) != receipt.get("sha256")
                        )
                    ):
                        ok = False
                ok = ok and all(
                    not Path(str(entry["path"])).exists()
                    for entry in cleanup_entries(row.get("cleanup_extras", "[]"))
                )
                ok = ok and all(
                    not Path(path).exists()
                    for path in json.loads(row.get("batch_cleanup_dirs") or "[]")
                )
                if result.get("result") != "merged_qbt_batch_and_qbt_removed":
                    ok = False
            except Exception:
                ok = False
        elif action == "delete_qbt_duplicate":
            keeper = resolve_keeper_path(Path(row.get("cleanup_path") or ""))
            if not keeper.is_file() and row.get("merge_plan"):
                for item in filter(None, row["merge_plan"].split("|")):
                    mode, source_text, destination_text = item.split("=>", 2)
                    if mode == "move" and source_text == str(row.get("cleanup_path") or ""):
                        keeper = Path(destination_text)
                        break
            try:
                keeper_ok = keeper.is_file()
                if keeper_ok:
                    verify_duplicate_keeper_cached(keeper)
            except Exception:
                keeper_ok = False
            retained_same_file = bool(
                result.get("result") == "removed_qbt_record_retained_file"
                and source is not None
                and same_file_identity(source, keeper)
            )
            ok = (
                bool(source)
                and (not source.exists() or retained_same_file)
                and not qbt_has_hash(client, row["hash"])
                and keeper_ok
            )
            try:
                ok = ok and all(
                    not Path(str(entry["path"])).exists()
                    for entry in cleanup_entries(result.get("cleanup_extras", row.get("cleanup_extras", "[]")))
                )
                ok = ok and all(
                    not Path(path).exists()
                    for path in json.loads(row.get("batch_cleanup_dirs") or "[]")
                )
                for item in filter(None, row.get("merge_plan", "").split("|")):
                    mode, source_text, destination_text = item.split("=>", 2)
                    source_path = Path(source_text)
                    destination_path = Path(destination_text)
                    ok = ok and not source_path.exists() and destination_path.is_file()
                if row.get("merge_plan"):
                    ok = ok and all(
                        not Path(path).exists()
                        for path in filter(None, row.get("merge_sources", "").split(";"))
                    )
                if row.get("merge_plan"):
                    ok = ok and result.get("result") == "deleted_qbt_duplicate_and_merged"
            except Exception:
                ok = False
        elif row.get("batch_members") and row["batch_members"] != "[]":
            try:
                planned_members = json.loads(row["batch_members"])
                receipts = json.loads(result.get("member_receipts") or "[]")
                ok = (
                    bool(planned_members)
                    and len(receipts) == len(planned_members)
                    and not qbt_has_hash(client, row["hash"])
                )
                if any("flat_destination" in member for member in planned_members):
                    ok = ok and all(
                        receipt.get("destination") == member.get("flat_destination")
                        and receipt.get("source") == member.get("source")
                        and receipt.get("size") == member.get("size")
                        and not Path(member["destination"]).exists()
                        for receipt, member in zip(receipts, planned_members)
                    )
                for receipt in receipts:
                    source_path = Path(str(receipt["source"]))
                    target_path = Path(str(receipt["destination"]))
                    if (
                        not target_path.is_file()
                        or target_path.stat().st_size != int(receipt["size"])
                        or (source_path != target_path and source_path.exists())
                    ):
                        ok = False
                        continue
                    if (
                        receipt.get("sha256")
                        and sha256_file(target_path) != receipt.get("sha256")
                    ):
                        ok = False
                if result.get("result") != "moved_and_qbt_removed":
                    ok = False
            except Exception:
                ok = False
            try:
                ok = ok and all(
                    not Path(str(entry["path"])).exists()
                    for entry in cleanup_entries(result.get("cleanup_extras", row.get("cleanup_extras", "[]")))
                )
            except Exception:
                ok = False
        else:
            ok = (
                bool(destination)
                and destination.exists()
                and destination.stat().st_size == int(row.get("source_size") or 0)
                and not qbt_has_hash(client, row["hash"])
            )
            if ok:
                try:
                    expected_hash = str(result.get("source_sha256") or "")
                    if expected_hash and sha256_file(destination) != expected_hash:
                        ok = False
                except Exception:
                    ok = False
            cleanup = Path(row["cleanup_path"]) if row.get("cleanup_path") else None
            if cleanup:
                ok = ok and not cleanup.exists()
            try:
                ok = ok and all(
                    not Path(str(entry["path"])).exists()
                    for entry in cleanup_entries(result.get("cleanup_extras", row.get("cleanup_extras", "[]")))
                )
            except Exception:
                ok = False
            for item in filter(None, row.get("merge_plan", "").split("|")):
                _, source_text, destination_text = item.split("=>", 2)
                source_path = Path(source_text)
                destination_path = Path(destination_text)
                ok = ok and not source_path.exists() and destination_path.exists()
        if result.get("result") == "already_absent":
            ok = False
        print(f"verify {'PASS' if ok else 'FAIL'} {row.get('qbt_name')}")
        failures += 0 if ok else 1
    return failures


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "plan-directory-extras":
        try:
            root = Path(argv[2])
            preflight_media_paths([root], False)
            client = QbtClient()
            if any(qbt_owns_path(info, root, client) for info in client.info()):
                raise ValueError(f"cleanup root remains qB-owned; preserving it: {root}")
            plan = plan_reviewed_directory_extras(root)
            save_reviewed_directory_cleanup_plan(Path(argv[3]), plan)
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        except (QbtError, OSError, ValueError) as exc:
            print(f"directory cleanup plan refused: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "apply-directory-extras":
        try:
            plan = load_reviewed_directory_cleanup_plan(Path(argv[2]))
            preflight_media_paths([Path(str(plan["root"]))], True)
            result = apply_reviewed_directory_extras(Path(argv[2]), QbtClient())
            print(json.dumps({
                "state": result["state"], "root": result["root"],
                "removed_files": result["removed_files"], "removed_dirs": result["removed_dirs"],
            }, ensure_ascii=False, indent=2))
            return 0
        except (QbtError, OSError, ValueError) as exc:
            print(f"directory cleanup apply refused: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "verify-directory-extras":
        try:
            plan = load_reviewed_directory_cleanup_plan(Path(argv[2]))
            preflight_media_paths([Path(str(plan["root"]))], False)
            result = verify_reviewed_directory_extras(Path(argv[2]), QbtClient())
            print(json.dumps({
                "state": result["state"], "root": result["root"],
                "removed_files": result["removed_files"], "removed_dirs": result["removed_dirs"],
            }, ensure_ascii=False, indent=2))
            return 0
        except (QbtError, OSError, ValueError) as exc:
            print(f"directory cleanup verification failed: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 2 and argv[1] == "inspect-plan-summary":
        print(json.dumps(summarize_plan(PLAN), ensure_ascii=False, indent=2))
        return 0
    if len(argv) == 2 and argv[1] == "inspect-errors":
        print(json.dumps(failed_result_rows(RESULTS), ensure_ascii=False, indent=2))
        return 0
    if len(argv) == 2 and argv[1] == "inspect-index-receipts":
        print(json.dumps(inspect_index_receipts(), ensure_ascii=False, indent=2))
        return 0
    if len(argv) == 4 and argv[1] == "supersede-index-receipt":
        try:
            receipt = supersede_index_receipt(argv[2], argv[3])
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return 0
        except (OSError, ValueError) as exc:
            print(f"index receipt supersede refused: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] in ("inspect-plan", "inspect-results"):
        plan = argv[1] == "inspect-plan"
        if plan and not re.fullmatch(r"[a-fA-F0-9]{40}", argv[2]):
            print("Expected one exact torrent hash", file=sys.stderr)
            return 2
        matches = result_rows_for_hash(PLAN if plan else RESULTS, argv[2])
        if not matches:
            print(f"sorter {'plan' if plan else 'result'} not found: {argv[2]}", file=sys.stderr)
            return 1
        print(json.dumps(matches, ensure_ascii=False, indent=2))
        return 0
    if len(argv) == 3 and argv[1] == "inspect-hash":
        try:
            client = QbtClient()
            torrent_hash = argv[2].strip().lower()
            matches = client.info(torrent_hash)
            if not matches:
                print(f"qB torrent not found: {torrent_hash}", file=sys.stderr)
                return 1
            row = matches[0]
            source = source_for(client, row)
            robot_girls_z_route = (
                robot_girls_z_grouped_route_details(client, row, source)
                if source is not None and "robotgirlsz" in norm(str(row.get("name") or ""))
                else None
            )
            print(json.dumps({
                "hash": row.get("hash"),
                "name": row.get("name"),
                "state": row.get("state"),
                "progress": row.get("progress"),
                "save_path": row.get("save_path"),
                "content_path": row.get("content_path"),
                "size": row.get("size"),
                "files": [
                    {
                        "name": item.get("name"),
                        "size": item.get("size"),
                        "priority": item.get("priority"),
                        "progress": item.get("progress"),
                        "availability": item.get("availability"),
                    }
                    for item in client.files(torrent_hash)
                ],
                "robot_girls_z_route": robot_girls_z_route,
            }, ensure_ascii=False, indent=2))
            return 0
        except QbtError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "inspect-path":
        try:
            client = QbtClient()
            target = Path(argv[2])
            if not target.is_absolute():
                print(f"target path must be absolute: {target}", file=sys.stderr)
                return 2
            matches = [info for info in client.info() if qbt_owns_path(info, target, client)]
            print(json.dumps([
                {
                    "hash": info.get("hash"),
                    "name": info.get("name"),
                    "state": info.get("state"),
                    "progress": info.get("progress"),
                    "amount_left": info.get("amount_left"),
                    "save_path": info.get("save_path"),
                    "content_path": info.get("content_path"),
                    "size": info.get("size"),
                }
                for info in matches
            ], ensure_ascii=False, indent=2))
            return 0
        except QbtError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "remove-empty-dir":
        target = Path(argv[2])
        try:
            if not target.is_absolute():
                print(f"target path must be absolute: {target}", file=sys.stderr)
                return 2
            with PinnedPaths([target], write=True) as pins:
                pinned = pins.resolve(target)
                if target.is_symlink() or pinned.resolve(strict=True) != target:
                    raise ValueError("refusing an aliased source directory")
                managed_paths = qbt_content_paths(QbtClient().info())
                roots = qbt_media_paths([])
                # A flattened sequel leaves a release wrapper, not an empty title.
                if target.parent.parent == WESTERN_SEQUELS_ROOT and target.parent.name.endswith("[w0]"):
                    if any(path_under(target, owner) for owner in managed_paths):
                        raise ValueError("qB still owns a parent of the release wrapper")
                    if any(
                        p.stem == target.name and p.suffix.lower() in VIDEO_EXTENSIONS
                        and not p.is_symlink() and p.is_file() and p.stat().st_size > 0
                        for p in pinned.parent.iterdir()
                    ):
                        roots = [pinned.parent]
                pins.recheck()
                remove_empty_source_directory(pinned, managed_paths, roots)
            print(json.dumps({"removed": True, "path": str(target)}, ensure_ascii=False))
            return 0
        except (QbtError, OSError, ValueError, RuntimeError) as exc:
            print(f"empty source directory retained: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] == "inspect-title":
        try:
            client = QbtClient()
            matches = qbt_title_matches(client.info(), argv[2])
            print(json.dumps([
                {
                    "hash": info.get("hash"),
                    "name": info.get("name"),
                    "state": info.get("state"),
                    "added_on": info.get("added_on"),
                    "last_activity": info.get("last_activity"),
                    "dlspeed": info.get("dlspeed"),
                    "num_seeds": info.get("num_seeds"),
                    "num_complete": info.get("num_complete"),
                    "progress": info.get("progress"),
                    "amount_left": info.get("amount_left"),
                    "save_path": info.get("save_path"),
                    "content_path": info.get("content_path"),
                    "size": info.get("size"),
                }
                for info in matches
            ], ensure_ascii=False, indent=2))
            return 0
        except QbtError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if len(argv) != 2 or argv[1] not in {
        "plan", "plan-stream", "apply", "apply-selected", "verify", "verify-selected", "recover-cleanup-selected",
        "flatten-mixed-selected", "sync-index-receipts",
    }:
        print(
            "usage: sort_finished_qbt_current.py plan|plan-stream|apply|apply-selected|verify|verify-selected|recover-cleanup-selected|flatten-mixed-selected|sync-index-receipts|inspect-index-receipts|supersede-index-receipt ID RESOLUTION|inspect-hash HASH|inspect-path ABSOLUTE_PATH|remove-empty-dir ABSOLUTE_PATH|inspect-title TITLE|inspect-plan HASH|inspect-plan-summary|inspect-results HASH|inspect-errors",
            file=sys.stderr,
        )
        return 2
    mode = argv[1]
    try:
        if mode == "sync-index-receipts":
            if not has_state(RESULTS):
                print(f"missing SQLite sorter results: {sorter_state_db(RESULTS)}#{RESULTS.name}", file=sys.stderr)
                return 2
            summary = sync_index_receipts(read_rows(RESULTS))
            print(
                "index_receipts " + " ".join(f"{key}={value}" for key, value in sorted(summary.items()))
            )
            return 0 if summary["pending"] == 0 else 1
        client = QbtClient()
        if mode in {"plan", "plan-stream"}:
            infos = client.info()
            preflight_media_paths(qbt_media_paths(infos), False)
            global MEDIA_MOUNT_PREFLIGHT_ACTIVE
            MEDIA_MOUNT_PREFLIGHT_ACTIVE = True
            selected = os.environ.get("QBT_PLAN_HASHES")
            if selected is not None and (mode != "plan" or STATE_DIR.resolve() == (REPO / "state/media-sort/sorter").resolve()):
                raise ValueError("QBT_PLAN_HASHES requires plan mode and isolated MEDIA_SORT_STATE_DIR")
            rows = (build_plan(client, infos_override=infos, plan_hashes=selected)
                    if mode == "plan" else build_plan_stream(client, infos))
            if "QBT_PRESERVE_EDITION" in os.environ:
                preserve_reviewed_edition(rows, selected, Path(os.environ["QBT_PRESERVE_EDITION"]))
            write_rows(PLAN, rows)
            apply_rows_count = sum(row.get("status") == "apply" for row in rows)
            review_count = len(rows) - apply_rows_count
            print(f"plan=SQLite:{sorter_state_db(PLAN)}#{PLAN.name}")
            print(f"completed_qbt_rows={len(rows)} apply_rows={apply_rows_count} review_rows={review_count}")
            for row in rows:
                print(
                    f"{row['status']}\t{row['action']}\t{row['qbt_name']}\t{row['source']}\t"
                    f"{row['destination'] or '-'}\t{row['reason']}"
                )
                if row.get("merge_count") != "0":
                    print(
                        f"  merge_count={row['merge_count']} merge_bytes={row['merge_bytes']} "
                        f"merge_sources={row['merge_sources']}"
                    )
                    for item in filter(None, row.get("merge_plan", "").split("|")):
                        print(f"  {item}")
            return 0
        if not has_state(PLAN):
            print(f"missing SQLite sorter plan: {sorter_state_db(PLAN)}#{PLAN.name}", file=sys.stderr)
            return 2
        rows = read_rows(PLAN)
        if mode.endswith("-selected"):
            rows = select_rows_for_hashes(rows, required=True)
        mount_paths = row_media_paths(rows)
        if mount_paths:
            preflight_media_paths(mount_paths, mode in {
                "apply", "apply-selected", "recover-cleanup-selected", "flatten-mixed-selected",
            })
            MEDIA_MOUNT_PREFLIGHT_ACTIVE = True
        if mode == "recover-cleanup-selected":
            return recover_cleanup_rows(client, rows)
        if mode == "flatten-mixed-selected":
            return flatten_mixed_selected_rows(client, rows)
        if mode in {"apply", "apply-selected"}:
            with PinnedPaths(mount_paths, write=True) as pins:
                results = apply_rows(client, rows, pins=pins)
                write_results(RESULTS, results)
                pins.recheck()
            receipt_summary = sync_index_receipts(results)
            counts: dict[str, int] = {}
            for result in results:
                counts[result.get("result", "error")] = counts.get(result.get("result", "error"), 0) + 1
            print(f"results=SQLite:{sorter_state_db(RESULTS)}#{RESULTS.name}")
            print(" ".join(f"{key}={value}" for key, value in sorted(counts.items())))
            print(
                "index_receipts "
                + " ".join(f"{key}={value}" for key, value in sorted(receipt_summary.items()))
            )
            return 0 if not counts.get("error") and receipt_summary["pending"] == 0 else 1
        results = read_rows(RESULTS) if has_state(RESULTS) else None
        failures = verify_rows(client, rows, results)
        print(f"verification_failures={failures}")
        return 0 if failures == 0 else 1
    except (QbtError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

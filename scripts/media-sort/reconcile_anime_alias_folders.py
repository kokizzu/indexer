#!/usr/bin/env python3
"""Safely consolidate known detached anime episode aliases into existing seasons."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO = SCRIPT_DIR.parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import sort_finished_qbt_current as sorter
import media_integrity_gate as gate
from media_integrity_gate import verify as verify_media_integrity
from media_mount_guard import PinnedPaths

STATE_DIR = Path(os.environ.get("MEDIA_SORT_ALIAS_RECONCILE_STATE", "state/media-sort/anime-alias-reconcile"))
if not STATE_DIR.is_absolute():
    STATE_DIR = REPO / STATE_DIR
PLAN = STATE_DIR / "plan.json"
MARKER_PLAN = STATE_DIR / "marker-plan.json"
MARKER_FOLDER = Path(
    "/media/kyz/sshflashtor/_as-new/"
    "Uchi no Otouto-domo ga Sumimasen, Please Excuse My Younger Brothers S01 2026 [24of_w0]=check"
)

SPECS = (
    {
        "key": "tensei-kizoku-s03",
        "season": 3,
        "total": 12,
        "display": "Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World",
        "source": "/media/kyz/sshflashtor/_as-new/Tensei Kizoku, Kantei Skill de Nariagaru S01 [36-36of_w0]",
        "canonical": "/media/kyz/sshflashtor/_as-new/Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World S03 2026 [-5,7-9,11-12,30,34-35of_w0]=check",
    },
    {
        "key": "chiramune-s01",
        "season": 1,
        "total": 24,
        "display": "Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle, Chiramune",
        "source": "/media/kyz/sshflashtor/_as-new/Chiramune S01 [23-23of_w0]",
        "canonical": "/media/kyz/sshflashtor/_as-new/Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle, Chiramune S01 2025 [22of_w0]=check",
    },
    {
        "key": "kikansha-s02",
        "season": 2,
        "total": 12,
        "display": "Kikansha no Mahou wa Tokubetsu desu, A Returners Magic Should Be Special",
        "source": "/media/kyz/sshflashtor/_as-new/Kikansha no Mahou wa Tokubetsu desu S01 [23-23of_w0]",
        "canonical": "/media/kyz/sshflashtor/_as-new/Kikansha no Mahou wa Tokubetsu desu, A Returners Magic Should Be Special S02 2026 [10of_w0]=check",
    },
    {
        "key": "prince-tennis-u17-final-s05",
        "season": 5,
        "total": 13,
        "verify_all_episodes": True,
        "display": "Shin Tennis no Ouji-sama, The Prince of Tennis II U-17 World Cup Final Member Selection Match",
        "source": "/media/kyz/sshflashtor/_as-new/The Prince of Tennis II - U-17 World Cup Final Member Selection Match S01 [12-13of_w0]",
        "canonical": "/media/kyz/sshflashtor/_as-new/Shin Tennis no Ouji-sama, The Prince of Tennis II - U-17 World Cup Final Member Selection Match S05 2026 [11of_w0]=check",
        "destination_root": "/media/kyz/sshflashtor/_as",
        "destination_base": "Shin Tennis no Ouji-sama, The Prince of Tennis II - U-17 World Cup Final Member Selection Match S05 2026",
        "destination_suffix": "",
    },
    {
        "key": "black-clover-s02",
        "season": 2,
        "total": 12,
        "display": "Black Clover",
        "source": "/media/kyz/sshflashtor/_as-new/Black Clover S01 [181-182of_w0]",
        "canonical": "/media/kyz/sshflashtor/_as-new/Black Clover S02 2026 [-9,11,179-180of_w0]=check",
    },
    {
        "key": "magical-girl-raising-project-restart-s02",
        "season": 2,
        "release_season": 1,
        "total": 12,
        "verify_all_episodes": True,
        "allow_singletons": True,
        "display": "Magical Girl Raising Project Restart, Mahou Shoujo Ikusei Keikaku Restart",
        "source": "/media/kyz/sshflashtor/_as-new/Mahou Shoujo Ikusei Keikaku restart, Magical Girl Raising Project restart S01 2026 [12of_w0]=check",
        "canonical": "/media/kyz/sshflashtor/_as-new/Mahou Shoujo Ikusei Keikaku restart, Magical Girl Raising Project restart S01 2026 [12of_w0]=check",
        "destination_root": "/media/kyz/sshflashtor/_as",
        "destination_base": "Magical Girl Raising Project Restart, Mahou Shoujo Ikusei Keikaku Restart S02 2026",
        "destination_suffix": "",
    },
)


def file_hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def qbt_owns_path(
    info: dict[str, Any], target: Path, qbt_client: sorter.QbtClient | None = None,
) -> bool:
    content = Path(str(info.get("content_path") or ""))
    if not content.is_absolute():
        return False
    resolved_target = target.resolve()
    resolved_content = content.resolve()
    if resolved_content.is_relative_to(resolved_target):
        return True
    # Only a shared ancestor can own this file through a contained member.
    if not resolved_target.is_relative_to(resolved_content):
        return False
    if "files" not in info:
        if qbt_client is None:
            return True
        info["files"] = qbt_client.files(str(info.get("hash") or ""))
    for item in info["files"]:
        try:
            if int(item.get("priority", 0)) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        relative = Path(str(item.get("name") or ""))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        member = content / relative
        if not sorter.path_under(member, content):
            continue
        if sorter.path_under(target, member) or sorter.path_under(member, target):
            return True
    return False


def snapshot(path: Path, episode: int | None, group: str, include_hash: bool = False,
             *, keeper_profile: str | None = None) -> dict[str, Any]:
    stat = path.stat()
    result = {
        "path": str(path),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "episode": episode,
        "group": group,
    }
    if include_hash:
        digest = gate.cached_digest_for_identity(path, stat, keeper_profile) if keeper_profile else None
        result["sha256"] = digest or file_hash(path)
        if gate.stat_identity(path, stat) != gate.stat_identity(path, path.stat()):
            raise ValueError(f"file changed while recording snapshot: {path}")
    return result


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".plan-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def episode_for(
    path: Path, season: int, release_season: int | None = None, *, allow_extension_suffix: bool = False,
) -> int | None:
    parsed = sorter.parse_season_episode(path.name)
    if parsed is not None:
        return parsed[1] if parsed[0] == season or parsed[0] == release_season else None
    mapped = sorter.global_anime_episode(path.name)
    if mapped is not None:
        return mapped[3] if mapped[2] == season else None
    loose = sorter.loose_episode(path.name)
    if loose is not None:
        return loose[1]
    if allow_extension_suffix:
        loose_stem = sorter.loose_episode(path.stem)
        if loose_stem is not None:
            return loose_stem[1]
    return sorter.parse_episode(path.name, season)


def release_label(path: Path) -> str:
    match = sorter.re.match(r"^\[([^\]]+)\]", path.name)
    return match.group(1).strip().casefold() if match else sorter.group_of(path.name).casefold()


def choose_keeper(
    paths: list[Path], display: str, *, allow_singleton: bool = False,
) -> tuple[Path, list[Path]]:
    if allow_singleton and len(paths) == 1:
        return paths[0], []
    by_group: dict[str, list[Path]] = {}
    for path in paths:
        by_group.setdefault(sorter.group_of(path.name), []).append(path)
    preferred = [
        path for group in ("ASW", "SubsPlease", "Trix")
        for path in by_group.get(group, [])
    ]
    judas = by_group.get("Judas", [])
    if preferred:
        keeper = min(preferred, key=lambda path: (path.stat().st_size, str(path).casefold()))
        title_key = sorter.norm(display)
        for candidate in judas:
            if title_key not in sorter.norm(candidate.name):
                continue
            if candidate.stat().st_size * 100 <= keeper.stat().st_size * 90:
                keeper = candidate
        return keeper, [path for path in paths if path != keeper]
    pool = judas or by_group.get("Other", [])
    if not pool:
        raise ValueError("episode has no eligible ASW/SubsPlease/Trix/Judas candidate")
    keeper = min(pool, key=lambda path: (path.stat().st_size, str(path).casefold()))
    return keeper, [path for path in paths if path != keeper]


def specs_for_run() -> tuple[dict[str, Any], ...]:
    requested = {
        value.strip()
        for value in os.environ.get("MEDIA_SORT_ALIAS_KEYS", "").split(",")
        if value.strip()
    }
    if not requested:
        return SPECS
    by_key = {spec["key"]: spec for spec in SPECS}
    missing = requested - by_key.keys()
    if missing:
        raise ValueError(f"unknown alias reconciliation key(s): {', '.join(sorted(missing))}")
    source_override = os.environ.get("MEDIA_SORT_ALIAS_SOURCE", "").strip()
    canonical_override = os.environ.get("MEDIA_SORT_ALIAS_CANONICAL", "").strip()
    if source_override or canonical_override:
        if len(requested) != 1:
            raise ValueError("source/canonical overrides require exactly one selected alias key")
        key = next(iter(requested))
        selected = dict(by_key[key])
        if source_override:
            selected["source"] = source_override
        if canonical_override:
            selected["canonical"] = canonical_override
        return (selected,)
    return tuple(spec for spec in SPECS if spec["key"] in requested)


def build_plan(
    specs: tuple[dict[str, Any], ...] | None = None,
    qbt_infos: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    qbt_client = None
    if qbt_infos is None:
        qbt_client = sorter.QbtClient()
        qbt_infos = qbt_client.info()
    if specs is None:
        specs = specs_for_run()
    records = []
    for spec in specs:
        source = Path(spec["source"])
        canonical = Path(spec["canonical"])
        if not source.is_dir() or not canonical.is_dir():
            raise FileNotFoundError(f"expected source and canonical season directories: {source} ; {canonical}")
        inventory: list[dict[str, Any]] = []
        episode_files: dict[int, list[Path]] = {}
        source_episodes: set[int] = set()
        folders = (canonical,) if canonical == source else (canonical, source)
        for folder in folders:
            for path in sorter.iter_library_files(folder):
                if path.suffix.lower() not in sorter.VIDEO_EXTENSIONS:
                    raise ValueError(f"unexpected sidecar requires separate review: {path}")
                episode = episode_for(path, spec["season"], spec.get("release_season"))
                if episode is None or episode < 1:
                    raise ValueError(f"cannot map file into the declared season: {path}")
                inventory.append(snapshot(path, episode, sorter.group_of(path.name)))
                episode_files.setdefault(episode, []).append(path)
                if path.is_relative_to(source):
                    source_episodes.add(episode)

        if not any(Path(item["path"]).parent == source for item in inventory):
            raise ValueError(f"source alias has no direct episode files: {source}")
        candidates: dict[str, dict[str, Any]] = {}
        candidate_episodes = set(episode_files) if spec.get("verify_all_episodes") else source_episodes
        for item in inventory:
            if item["episode"] in candidate_episodes:
                path = Path(item["path"])
                candidates[item["path"]] = snapshot(path, item["episode"], item["group"], include_hash=True)
                if any(qbt_owns_path(info, path, qbt_client) for info in qbt_infos):
                    raise ValueError(f"qB manages detached reconciliation candidate: {path}")

        keepers = []
        losers = []
        plan_episodes = candidate_episodes
        for episode in sorted(plan_episodes):
            paths = episode_files[episode]
            keeper, losing_paths = choose_keeper(
                paths, spec["display"], allow_singleton=bool(spec.get("allow_singletons")),
            )
            if keeper.is_relative_to(source):
                keeper_hash = candidates[str(keeper)]["sha256"]
                exact_canonical_copies = [
                    path for path in paths
                    if path.is_relative_to(canonical)
                    and candidates[str(path)]["sha256"] == keeper_hash
                ]
                if exact_canonical_copies:
                    keeper = min(exact_canonical_copies, key=lambda path: str(path).casefold())
                    losing_paths = [path for path in paths if path != keeper]
            keepers.append(candidates[str(keeper)])
            losers.extend(candidates[str(path)] for path in losing_paths)

        episodes = sorted(episode_files)
        marker_total, watch_state, suffix = sorter.folder_marker_metadata(canonical.name)
        total = spec["total"] or marker_total
        marker = sorter.format_episode_marker(episodes, watch_state=watch_state, total=total)
        base = str(spec.get("destination_base") or sorter.re.sub(r"\s+\[[^\]]*\].*$", "", canonical.name))
        destination_parent = Path(spec.get("destination_root") or canonical.parent)
        suffix = str(spec.get("destination_suffix", suffix))
        destination = destination_parent / f"{base} {marker}{suffix}"
        if not destination_parent.is_dir():
            raise FileNotFoundError(f"destination root is not present: {destination_parent}")
        if destination != canonical and destination.exists():
            raise FileExistsError(f"destination season already exists: {destination}")
        moves = []
        for keeper in keepers:
            path = Path(keeper["path"])
            if path.parent == source and source != canonical:
                target = canonical / path.name
                if target.exists():
                    raise FileExistsError(f"keeper destination already exists: {target}")
                moves.append({"source": str(path), "destination": str(target), "sha256": keeper["sha256"]})
        records.append({
            **spec,
            "source": str(source),
            "canonical": str(canonical),
            "destination": str(destination),
            "inventory": inventory,
            "candidates": candidates,
            "keepers": keepers,
            "losers": losers,
            "moves": moves,
            "episodes": episodes,
            "completed_moves": [],
            "completed_deletes": [],
            "renamed": False,
            "source_removed": False,
        })
    return {"version": 1, "verified_keepers": {}, "applied": False, "records": records}


def load_plan() -> dict[str, Any]:
    return json.loads(PLAN.read_text(encoding="utf-8"))


def current_file_path(record: dict[str, Any], path: Path) -> Path:
    source = Path(record["source"])
    original_canonical = Path(record["canonical"])
    destination_canonical = Path(record["destination"])
    renamed_on_disk = record.get("renamed") or (
        not original_canonical.exists() and destination_canonical.is_dir()
    )
    moved = {
        item["source"]: item
        for item in record["moves"]
        if item["source"] in record.get("completed_moves", [])
    }
    move = moved.get(str(path))
    if move:
        path = Path(move["destination"])
    canonical = destination_canonical if renamed_on_disk else original_canonical
    if renamed_on_disk and path.is_relative_to(original_canonical):
        path = canonical / path.relative_to(original_canonical)
    elif renamed_on_disk and path.is_relative_to(source):
        path = canonical / path.relative_to(source)
    return path


def current_matches(record: dict[str, Any]) -> None:
    source = Path(record["source"])
    original_canonical = Path(record["canonical"])
    destination_canonical = Path(record["destination"])
    renamed_on_disk = record.get("renamed") or (not original_canonical.exists() and destination_canonical.is_dir())
    canonical = destination_canonical if renamed_on_disk else original_canonical
    deleted = set(record["completed_deletes"])
    expected: set[str] = set()
    for item in record["inventory"]:
        original = Path(item["path"])
        if str(original) in deleted:
            continue
        if str(original) in record["completed_moves"]:
            path = current_file_path(record, original)
            move = next(move for move in record["moves"] if move["source"] == str(original))
            if not path.is_file() or path.stat().st_size != item["size"] or file_hash(path) != move["sha256"]:
                raise ValueError(f"completed move is not present at its verified destination: {path}")
            expected.add(str(path))
            continue
        path = current_file_path(record, original)
        if not path.is_file() or path.stat().st_size != item["size"] or path.stat().st_mtime_ns != item["mtime_ns"]:
            raise ValueError(f"planned file changed since inventory: {path}")
        expected.add(str(path))
    actual = {str(path) for folder in (canonical, source) for path in sorter.iter_videos(folder)}
    if actual != expected:
        raise ValueError(f"folder contents changed since inventory: {record['key']}")


def verify() -> None:
    plan = load_plan()
    receipts_db = sorter.Path(os.environ.get("MEDIA_INTEGRITY_ROOT", "state/media-sort/full_decode"))
    if not receipts_db.is_absolute():
        receipts_db = REPO / receipts_db
    receipts_db = receipts_db / "receipts.sqlite"
    qbt_client = sorter.QbtClient()
    qbt_infos = qbt_client.info()
    verified: dict[str, str] = dict(plan.get("verified_keepers", {}))
    verified_hardsubs: dict[str, dict[str, Any]] = dict(plan.get("verified_hardsubs", {}))
    sample_path_value = os.environ.get("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH", "").strip()
    sample_seconds_value = os.environ.get("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS", "").strip()
    if bool(sample_path_value) != bool(sample_seconds_value):
        raise ValueError("hard-sub confirmation requires both sample path and frame timestamp")
    hardsub_sample: dict[str, Any] | None = None
    if sample_path_value:
        try:
            sample_seconds = float(sample_seconds_value)
        except ValueError as exc:
            raise ValueError("hard-sub frame timestamp must be numeric") from exc
        sample_path = str(Path(sample_path_value).expanduser().absolute())
        sample = next(
            (item for record in plan["records"] for item in record["keepers"] if item["path"] == sample_path),
            None,
        )
        if sample is None or sample_seconds < 0:
            raise ValueError("hard-sub sample must name a keeper and a nonnegative frame timestamp")
        hardsub_sample = {
            "path": sample_path,
            "sha256": sample["sha256"],
            "seconds": sample_seconds,
            "release_label": release_label(Path(sample_path)),
            "method": "manual-frame-inspection",
        }
    for record in plan["records"]:
        current_matches(record)
        for keeper in record["keepers"]:
            path = current_file_path(record, Path(keeper["path"]))
            if any(qbt_owns_path(info, path, qbt_client) for info in qbt_infos):
                raise ValueError(f"qB ownership appeared before verification: {path}")
            digest = verify_media_integrity(path)
            if digest != keeper["sha256"]:
                raise ValueError(f"content changed during full decode: {path}")
            with sqlite3.connect(receipts_db) as connection:
                row = connection.execute("SELECT result FROM receipts WHERE hash=?", (digest,)).fetchone()
            if row is None:
                raise ValueError(f"full-decode receipt missing: {path}")
            receipt = json.loads(row[0])
            subs = [stream for stream in receipt["probe"].get("streams", []) if stream.get("codec_type") == "subtitle"]
            english = [stream for stream in subs if str(stream.get("tags", {}).get("language", "")).lower() in {"eng", "en"}
                       or "english" in str(stream.get("tags", {}).get("title", "")).lower()]
            if not english:
                if hardsub_sample is None or release_label(path) != hardsub_sample["release_label"]:
                    raise ValueError(f"no explicitly tagged English subtitle stream in keeper; duplicates retained: {path}")
                if str(path) == hardsub_sample["path"] and digest != hardsub_sample["sha256"]:
                    raise ValueError(f"hard-sub sample content changed: {path}")
                verified_hardsubs[keeper["path"]] = {
                    "sha256": digest,
                    "sample_path": hardsub_sample["path"],
                    "sample_seconds": hardsub_sample["seconds"],
                    "release_label": hardsub_sample["release_label"],
                }
            verified[keeper["path"]] = digest
            print(
                f"KEEPER VERIFIED\t{path}\t{keeper['size']} bytes\tsha256={digest}\t"
                f"English subtitle streams={len(english)} hardsub-confirmed={keeper['path'] in verified_hardsubs}",
                flush=True,
            )
    plan["verified_keepers"] = verified
    plan["verified_hardsubs"] = verified_hardsubs
    atomic_json(PLAN, plan)
    print(f"verified_keepers={len(verified)} verified_hardsubs={len(verified_hardsubs)}")


def apply() -> None:
    plan = load_plan()
    if not plan.get("verified_keepers"):
        raise ValueError("verify the frozen plan before apply")
    verified_hardsubs = plan.get("verified_hardsubs", {})
    if any(plan["verified_keepers"].get(path) != evidence.get("sha256") for path, evidence in verified_hardsubs.items()):
        raise ValueError("hard-sub verification receipt changed")
    qbt_client = sorter.QbtClient()
    qbt_infos = qbt_client.info()
    for record_index, record in enumerate(plan["records"]):
        current_matches(record)
        for item in record["candidates"].values():
            if any(qbt_owns_path(info, Path(item["path"]), qbt_client) for info in qbt_infos):
                raise ValueError(f"qB ownership appeared before apply: {item['path']}")
        for keeper in record["keepers"]:
            if plan["verified_keepers"].get(keeper["path"]) != keeper["sha256"]:
                raise ValueError(f"keeper lacks a matching successful verification: {keeper['path']}")

    for record in plan["records"]:
        for move in record["moves"]:
            source, destination = Path(move["source"]), Path(move["destination"])
            if move["source"] in record["completed_moves"]:
                continue
            sorter.preflight_media_paths([source, destination], True)
            with PinnedPaths([source, destination], write=True) as pinned:
                pinned_source = pinned.resolve(source)
                pinned_destination = pinned.resolve(destination)
                if (
                    not pinned_source.is_file()
                    or pinned_destination.exists()
                    or file_hash(pinned_source) != move["sha256"]
                ):
                    raise ValueError(f"move no longer matches frozen plan: {source} -> {destination}")
                pinned_source.rename(pinned_destination)
                pinned.recheck()
            record["completed_moves"].append(move["source"])
            atomic_json(PLAN, plan)
            print(f"MOVED\t{source}\t{destination}\t{move['sha256']}", flush=True)
        for loser in record["losers"]:
            path = Path(loser["path"])
            if loser["path"] in record["completed_deletes"]:
                continue
            sorter.preflight_media_paths([path], True)
            with PinnedPaths([path], write=True) as pinned:
                pinned_path = pinned.resolve(path)
                if not pinned_path.is_file() or file_hash(pinned_path) != loser["sha256"]:
                    raise ValueError(f"duplicate changed since plan: {path}")
                pinned_path.unlink()
                pinned.recheck()
            record["completed_deletes"].append(loser["path"])
            atomic_json(PLAN, plan)
            print(f"DELETED VERIFIED DUPLICATE\t{path}\t{loser['size']} bytes\t{loser['sha256']}", flush=True)
        old, new = Path(record["canonical"]), Path(record["destination"])
        if old != new and not record["renamed"]:
            sorter.preflight_media_paths([old, new], True)
            with PinnedPaths([old, new], write=True) as pinned:
                old_pinned, new_pinned = pinned.resolve(old), pinned.resolve(new)
                if old_pinned.exists() and not new_pinned.exists():
                    old_pinned.rename(new_pinned)
                elif not new_pinned.is_dir():
                    raise ValueError(f"renamed canonical season missing: {new}")
                pinned.recheck()
            record["renamed"] = True
            atomic_json(PLAN, plan)
        source = Path(record["source"])
        if source.exists() and not record["source_removed"]:
            sorter.preflight_media_paths([source], True)
            with PinnedPaths([source], write=True) as pinned:
                pinned_source = pinned.resolve(source)
                if any(pinned_source.iterdir()):
                    raise ValueError(f"source alias still contains files; preserved: {source}")
                pinned_source.rmdir()
                pinned.recheck()
            record["source_removed"] = True
            atomic_json(PLAN, plan)
        elif not source.exists() and not record["source_removed"]:
            record["source_removed"] = True
            atomic_json(PLAN, plan)
        print(f"MERGED\t{record['key']}\t{new}\tunique_episodes={len(record['episodes'])}", flush=True)
    plan["applied"] = True
    atomic_json(PLAN, plan)


def build_marker_plan(
    folder: Path = MARKER_FOLDER,
    season: int = 1,
    total: int | None = 24,
    focus_episode: int = 24,
    qbt_infos: list[dict[str, Any]] | None = None,
    destination_root: Path | None = None,
    destination_base: str | None = None,
) -> dict[str, Any]:
    qbt_client = None
    if qbt_infos is None:
        qbt_client = sorter.QbtClient()
        qbt_infos = qbt_client.info()
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    files = sorter.iter_videos(folder)
    by_episode: dict[int, list[Path]] = {}
    inventory = []
    preserved_extras = []
    for path in files:
        relative_parts = path.relative_to(folder).parts
        if relative_parts and relative_parts[0].casefold() == "extras":
            if any(qbt_owns_path(info, path, qbt_client) for info in qbt_infos):
                raise ValueError(f"qB manages marker-reconciliation file: {path}")
            extra = snapshot(path, None, sorter.group_of(path.name), include_hash=True)
            inventory.append(extra)
            preserved_extras.append(extra)
            continue
        episode = episode_for(path, season, allow_extension_suffix=True)
        if episode is None:
            raise ValueError(f"missing episode identity in {folder}: {path}")
        by_episode.setdefault(episode, []).append(path)
        if any(qbt_owns_path(info, path, qbt_client) for info in qbt_infos):
            raise ValueError(f"qB manages marker-reconciliation file: {path}")
        inventory.append(snapshot(path, episode, sorter.group_of(path.name)))
    if not by_episode or min(by_episode) < 1 or (total is not None and max(by_episode) > total):
        raise ValueError(f"actual episode set is outside 1-{total}: {sorted(by_episode)}")
    if focus_episode not in by_episode:
        raise ValueError(f"focus episode {focus_episode} is not present: {sorted(by_episode)}")
    keepers = []
    losers = []
    # Only reuse exact playback receipts for keepers. Deletion candidates still get fresh hashes.
    profile = gate.decode_profile()
    for episode, candidates in sorted(by_episode.items()):
        keeper, losing_paths = choose_keeper(candidates, "", allow_singleton=True)
        keepers.append(snapshot(keeper, episode, sorter.group_of(keeper.name), include_hash=True,
                                keeper_profile=profile))
        losers.extend(
            snapshot(path, episode, sorter.group_of(path.name), include_hash=True)
            for path in losing_paths
        )
    focus = next(item for item in keepers if item["episode"] == focus_episode)
    _, watch_state, suffix = sorter.folder_marker_metadata(folder.name)
    if os.environ.get("MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX", "0") == "1":
        suffix = sorter.re.sub(r"=(?:check|raw)(?==|$)", "", suffix, flags=sorter.re.I)
    allow_missing_english_subtitles = bool(
        sorter.re.search(r"(?:^|=)raw(?:=|$)", suffix, flags=sorter.re.I)
    )
    marker = sorter.format_episode_marker(by_episode, watch_state=watch_state, total=total)
    current_base = sorter.re.sub(r"\s+\[[^\]]*\].*$", "", folder.name)
    base = (destination_base or current_base).strip()
    if not base or Path(base).name != base or base in {".", ".."}:
        raise ValueError(f"marker destination base must be a non-empty folder name: {base!r}")
    destination_parent = destination_root if destination_root is not None else folder.parent
    if not destination_parent.is_absolute():
        raise ValueError(f"marker destination root must be absolute: {destination_parent}")
    if not destination_parent.is_dir():
        raise FileNotFoundError(f"marker destination root is not present: {destination_parent}")
    if destination_parent == folder or folder in destination_parent.parents:
        raise ValueError(f"marker destination root cannot be inside the source folder: {destination_parent}")
    destination = destination_parent / f"{base} {marker}{suffix}"
    if destination.exists() and destination != folder:
        raise FileExistsError(f"marker-corrected folder already exists: {destination}")
    return {
        "version": 1,
        "folder": str(folder),
        "destination": str(destination),
        "season": season,
        "total": total,
        "focus_episode": focus_episode,
        "inventory": inventory,
        "preserved_extras": preserved_extras,
        "keepers": keepers,
        "losers": losers,
        "completed_deletes": [],
        "verified_keepers": {},
        "verified_hardsubs": {},
        "verified_extras": {},
        "allow_missing_english_subtitles": allow_missing_english_subtitles,
        "missing_english_subtitles": [],
        "focus": focus,
        "verified_hash": "",
        "renamed": False,
    }


def parse_marker_plan_args(argv: list[str]) -> tuple[Path, int, int | None, int]:
    if len(argv) == 2 and argv[1] == "marker-plan":
        return MARKER_FOLDER, 1, 24, 24
    if len(argv) == 6 and argv[1] == "marker-plan":
        total = None if argv[4].lower() in {"none", "unknown", "0"} else int(argv[4])
        return Path(argv[2]), int(argv[3]), total, int(argv[5])
    raise ValueError("marker-plan expects either no arguments or FOLDER SEASON TOTAL|unknown FOCUS_EPISODE")


def current_marker_path(
    plan: dict[str, Any], path: Path, pinned: PinnedPaths | None = None,
) -> Path:
    old = Path(plan["folder"])
    new = Path(plan["destination"])
    old_check = pinned.resolve(old) if pinned is not None else old
    new_check = pinned.resolve(new) if pinned is not None else new
    renamed = plan.get("renamed") or (not old_check.exists() and new_check.is_dir())
    current = new / path.relative_to(old) if renamed else path
    return pinned.resolve(current) if pinned is not None else current


def current_marker_matches(plan: dict[str, Any], pinned: PinnedPaths | None = None) -> None:
    old = Path(plan["folder"])
    new = Path(plan["destination"])
    old_check = pinned.resolve(old) if pinned is not None else old
    new_check = pinned.resolve(new) if pinned is not None else new
    renamed = plan.get("renamed") or (not old_check.exists() and new_check.is_dir())
    current_root = new if renamed else old
    if pinned is not None:
        current_root = pinned.resolve(current_root)
    deleted = set(plan.get("completed_deletes", []))
    expected = set()
    for item in plan["inventory"]:
        original = Path(item["path"])
        if str(original) in deleted:
            continue
        path = current_marker_path(plan, original, pinned)
        if not path.is_file() or path.stat().st_size != item["size"] or path.stat().st_mtime_ns != item["mtime_ns"]:
            raise ValueError(f"marker plan file changed: {path}")
        expected.add(str(path))
    actual = {str(path) for path in sorter.iter_videos(current_root)}
    if actual != expected:
        raise ValueError(f"marker folder contents changed: {current_root}")


def verify_marker() -> None:
    plan = json.loads(MARKER_PLAN.read_text(encoding="utf-8"))
    current_marker_matches(plan)
    reviews = json.loads(os.environ.get("MEDIA_SORT_MARKER_EN_TRACKS", "{}"))
    if not isinstance(reviews, dict):
        raise ValueError("expected reviewed English tracks keyed by keeper SHA256")
    softsubs = {}
    receipts_db = Path(os.environ.get("MEDIA_INTEGRITY_ROOT", "state/media-sort/full_decode"))
    if not receipts_db.is_absolute():
        receipts_db = REPO / receipts_db
    verified: dict[str, str] = {}
    verified_hardsubs: dict[str, dict[str, Any]] = {}
    verified_extras: dict[str, str] = {}
    missing_english: list[dict[str, Any]] = []
    sample_path_value = os.environ.get("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH", "").strip()
    sample_seconds_value = os.environ.get("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS", "").strip()
    if bool(sample_path_value) != bool(sample_seconds_value):
        raise ValueError("hard-sub confirmation requires both sample path and frame timestamp")
    hardsub_sample: dict[str, Any] | None = None
    if sample_path_value:
        try:
            sample_seconds = float(sample_seconds_value)
        except ValueError as exc:
            raise ValueError("hard-sub frame timestamp must be numeric") from exc
        sample_path = str(Path(sample_path_value).expanduser().absolute())
        sample = next((item for item in plan.get("keepers", [plan["focus"]]) if item["path"] == sample_path), None)
        if sample is None or sample_seconds < 0:
            raise ValueError("hard-sub sample must name a keeper and a nonnegative frame timestamp")
        sample_path = str(current_marker_path(plan, Path(sample_path)))
        hardsub_sample = {
            "path": sample_path,
            "sha256": sample["sha256"],
            "seconds": sample_seconds,
            "release_label": release_label(Path(sample_path)),
            "method": "manual-frame-inspection",
        }
    with sqlite3.connect(receipts_db / "receipts.sqlite") as connection:
        qbt_client = sorter.QbtClient()
        qbt_infos = qbt_client.info()
        for keeper in plan.get("keepers", [plan["focus"]]):
            focus_path = current_marker_path(plan, Path(keeper["path"]))
            digest = verify_media_integrity(focus_path)
            if digest != keeper["sha256"]:
                raise ValueError(f"keeper content changed during decode: {focus_path}")
            row = connection.execute("SELECT result FROM receipts WHERE hash=?", (digest,)).fetchone()
            if row is None:
                raise ValueError(f"full-decode receipt missing: {focus_path}")
            receipt = json.loads(row[0])
            subs = [stream for stream in receipt["probe"].get("streams", []) if stream.get("codec_type") == "subtitle"]
            english = [stream for stream in subs if str(stream.get("tags", {}).get("language", "")).lower() in {"eng", "en"}
                       or "english" in str(stream.get("tags", {}).get("title", "")).lower()]
            if not english and digest in reviews:
                from inspect_embedded_subtitle import reviewed_english
                track = reviewed_english(focus_path, reviews.pop(digest), receipt["probe"])
                softsubs[keeper["path"]] = {"sha256": digest, **track}
                english = [track]
            if not english:
                if not plan.get("allow_missing_english_subtitles"):
                    if hardsub_sample is None or release_label(focus_path) != hardsub_sample["release_label"]:
                        raise ValueError(f"no explicitly tagged English subtitle stream: {focus_path}")
                    if str(focus_path) == hardsub_sample["path"] and digest != hardsub_sample["sha256"]:
                        raise ValueError(f"hard-sub sample content changed: {focus_path}")
                    verified_hardsubs[keeper["path"]] = {
                        "sha256": digest,
                        "sample_path": hardsub_sample["path"],
                        "sample_seconds": hardsub_sample["seconds"],
                        "release_label": hardsub_sample["release_label"],
                    }
                else:
                    missing_english.append({"episode": keeper["episode"], "path": str(focus_path)})
            if any(qbt_owns_path(info, focus_path, qbt_client) for info in qbt_infos):
                raise ValueError(f"qB ownership appeared during marker verification: {focus_path}")
            verified[keeper["path"]] = digest
            print(
                f"MARKER KEEPER VERIFIED\t{focus_path}\t{keeper['size']} bytes\t"
                f"English subtitle streams={len(english)}",
                flush=True,
            )
        for extra in plan.get("preserved_extras", []):
            path = current_marker_path(plan, Path(extra["path"]))
            digest = verify_media_integrity(path)
            if digest != extra["sha256"]:
                raise ValueError(f"preserved extra content changed during decode: {path}")
            row = connection.execute("SELECT result FROM receipts WHERE hash=?", (digest,)).fetchone()
            if row is None:
                raise ValueError(f"full-decode receipt missing for preserved extra: {path}")
            if any(qbt_owns_path(info, path, qbt_client) for info in qbt_infos):
                raise ValueError(f"qB ownership appeared during marker verification: {path}")
            verified_extras[extra["path"]] = digest
            print(f"MARKER EXTRA VERIFIED\t{path}\t{extra['size']} bytes", flush=True)
    if reviews:
        raise ValueError("unmatched English track approvals")
    plan["verified_softsubs"] = softsubs
    plan["verified_keepers"] = verified
    plan["verified_hardsubs"] = verified_hardsubs
    plan["verified_extras"] = verified_extras
    plan["missing_english_subtitles"] = missing_english
    plan["verified_hash"] = verified[plan["focus"]["path"]]
    atomic_json(MARKER_PLAN, plan)
    print(
        f"verified_keepers={len(verified)} planned_duplicate_deletes={len(plan.get('losers', []))} "
        f"missing_english_subtitles={len(missing_english)} verified_hardsubs={len(verified_hardsubs)}"
    )


def apply_marker() -> None:
    plan = json.loads(MARKER_PLAN.read_text(encoding="utf-8"))
    keepers = plan.get("keepers", [plan["focus"]])
    verified = plan.get("verified_keepers", {})
    if any(verified.get(item["path"]) != item["sha256"] for item in keepers):
        raise ValueError("verify every episode keeper before changing the marker")
    verified_extras = plan.get("verified_extras", {})
    if any(verified_extras.get(item["path"]) != item["sha256"] for item in plan.get("preserved_extras", [])):
        raise ValueError("verify every preserved extra before changing the marker")
    verified_hardsubs = plan.get("verified_hardsubs", {})
    if any(verified.get(path) != receipt.get("sha256") for path, receipt in verified_hardsubs.items()):
        raise ValueError("hard-sub verification receipt changed")
    for path, track in plan.get("verified_softsubs", {}).items():
        if path not in verified or verified[path] != track["sha256"] or path != track["path"]:
            raise ValueError("soft-sub verification receipt changed")
    if plan.get("missing_english_subtitles") and not sorter.re.search(
        r"(?:^|=)raw(?:=|$)", Path(plan["destination"]).name, flags=sorter.re.I
    ):
        raise ValueError("keep the raw suffix while English subtitles remain missing")
    current_marker_matches(plan)
    qbt_client = sorter.QbtClient()
    qbt_infos = qbt_client.info()
    for item in plan["inventory"]:
        if any(qbt_owns_path(info, Path(item["path"]), qbt_client) for info in qbt_infos):
            raise ValueError(f"qB ownership appeared before marker rename: {item['path']}")
    completed_deletes = set(plan.get("completed_deletes", []))
    for loser in plan.get("losers", []):
        path = Path(loser["path"])
        if str(path) in completed_deletes:
            continue
        sorter.preflight_media_paths([path], True)
        with PinnedPaths([path], write=True) as pinned:
            pinned_path = pinned.resolve(path)
            if not pinned_path.is_file() or file_hash(pinned_path) != loser["sha256"]:
                raise ValueError(f"duplicate changed since marker plan: {path}")
            pinned_path.unlink()
            pinned.recheck()
        completed_deletes.add(str(path))
        plan["completed_deletes"] = sorted(completed_deletes)
        atomic_json(MARKER_PLAN, plan)
        print(f"DELETED VERIFIED DUPLICATE\t{path}\t{loser['size']} bytes\t{loser['sha256']}", flush=True)
    old, new = Path(plan["folder"]), Path(plan["destination"])
    sorter.preflight_media_paths([old, new], True)
    with PinnedPaths([old, new], write=True) as pinned:
        old_pinned = pinned.resolve(old)
        new_pinned = pinned.resolve(new)
        if old != new and not plan.get("renamed"):
            if old_pinned.exists() and new_pinned.exists():
                raise FileExistsError(f"marker destination appeared after planning: {new}")
            if old_pinned.exists():
                old_pinned.rename(new_pinned)
            elif not new_pinned.is_dir():
                raise ValueError(f"marker-corrected folder missing: {new}")
            plan["renamed"] = True
            atomic_json(MARKER_PLAN, plan)
        pinned.recheck()
        current_marker_matches(plan, pinned)
        pinned.recheck()
    print(f"MARKER RENAMED\t{old}\t{new}", flush=True)


def main(argv: list[str]) -> int:
    modes = {"plan", "verify", "apply", "marker-plan", "marker-verify", "marker-apply"}
    marker_plan_args = len(argv) == 6 and argv[1] == "marker-plan"
    if len(argv) < 2 or argv[1] not in modes or (len(argv) != 2 and not marker_plan_args):
        print("usage: reconcile_anime_alias_folders.py plan|verify|apply|marker-plan [FOLDER SEASON TOTAL FOCUS_EPISODE]|marker-verify|marker-apply", file=sys.stderr)
        return 2
    try:
        if argv[1] == "plan":
            sorter.preflight_media_paths(sorter.qbt_media_paths([]), False)
            value = build_plan()
            atomic_json(PLAN, value)
            print(f"plan={PLAN}")
            for record in value["records"]:
                print(f"{record['key']}\tepisodes={record['episodes']}\tkeepers={len(record['keepers'])}\tdelete={len(record['losers'])}")
                for move in record["moves"]:
                    print(f"  MOVE {move['source']} -> {move['destination']} size={Path(move['source']).stat().st_size}")
                for loser in record["losers"]:
                    print(f"  DELETE {loser['path']} size={loser['size']} keeper-by-episode={next(k['path'] for k in record['keepers'] if k['episode'] == loser['episode'])}")
                print(f"  RENAME {record['canonical']} -> {record['destination']}")
                print(f"  REMOVE_EMPTY_ALIAS {record['source']}")
            return 0
        if argv[1] == "marker-plan":
            folder, season, total, focus_episode = parse_marker_plan_args(argv)
            destination_root_value = os.environ.get("MEDIA_SORT_MARKER_DESTINATION_ROOT", "").strip()
            destination_root = Path(destination_root_value) if destination_root_value else None
            destination_base = os.environ.get("MEDIA_SORT_MARKER_DESTINATION_BASE", "").strip() or None
            mount_paths = [folder] + ([destination_root] if destination_root is not None else [])
            sorter.preflight_media_paths(mount_paths, False)
            value = build_marker_plan(
                folder,
                season,
                total,
                focus_episode,
                destination_root=destination_root,
                destination_base=destination_base,
            )
            atomic_json(MARKER_PLAN, value)
            episodes = sorted({item["episode"] for item in value["keepers"]})
            print(f"plan={MARKER_PLAN}")
            print(
                f"{value['folder']} -> {value['destination']} episodes={episodes} total={value['total']} "
                f"focus={value['focus']['path']} size={value['focus']['size']} "
                f"preserved_extras={len(value.get('preserved_extras', []))}"
            )
            for loser in value.get("losers", []):
                keeper = next(item for item in value["keepers"] if item["episode"] == loser["episode"])
                print(f"  DELETE {loser['path']} size={loser['size']} keeper={keeper['path']} size={keeper['size']}")
            return 0
        plan_path = MARKER_PLAN if argv[1].startswith("marker-") else PLAN
        value = json.loads(plan_path.read_text(encoding="utf-8"))
        paths = sorter.media_paths_in_data(value)
        if paths:
            sorter.preflight_media_paths(paths, argv[1] in {"apply", "marker-apply"})
        if argv[1] == "marker-verify":
            verify_marker()
        elif argv[1] == "marker-apply":
            apply_marker()
        elif argv[1] == "verify":
            verify()
        else:
            apply()
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

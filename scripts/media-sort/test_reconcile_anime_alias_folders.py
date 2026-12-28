#!/usr/bin/env python3
"""Regression coverage for duplicate singleton anime season aliases."""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile


SCRIPT = Path(__file__).with_name("reconcile_anime_alias_folders.py")
SPEC = importlib.util.spec_from_file_location("reconcile_anime_alias_folders_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
PIN_CALLS = []


class RecordingPinnedPaths:
    def __init__(self, paths, write=False):
        self.paths = [Path(path) for path in paths]
        self.write = write
        self.active = False

    def __enter__(self):
        PIN_CALLS.append((self.paths, self.write))
        self.active = True
        return self

    def resolve(self, path):
        return Path(path)

    def recheck(self):
        assert self.active

    def __exit__(self, _exc_type, _exc, _traceback):
        self.active = False
        return False


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def main() -> None:
    MODULE.sorter.preflight_media_paths = lambda *_args, **_kwargs: []
    MODULE.PinnedPaths = RecordingPinnedPaths
    assert MODULE.episode_for(
        Path("[Judas] ACCA 13-ku Kansatsu-ka - 01.mkv"), 1, allow_extension_suffix=True,
    ) == 1
    previous_env = {
        key: os.environ.get(key)
        for key in (
            "MEDIA_SORT_ALIAS_KEYS",
            "MEDIA_SORT_ALIAS_SOURCE",
            "MEDIA_SORT_ALIAS_CANONICAL",
        )
    }
    try:
        os.environ["MEDIA_SORT_ALIAS_KEYS"] = "black-clover-s02"
        assert [spec["key"] for spec in MODULE.specs_for_run()] == ["black-clover-s02"]
        os.environ["MEDIA_SORT_ALIAS_SOURCE"] = "/tmp/black-clover-source"
        os.environ["MEDIA_SORT_ALIAS_CANONICAL"] = "/tmp/black-clover-canonical"
        overridden = MODULE.specs_for_run()
        assert len(overridden) == 1
        assert overridden[0]["source"] == "/tmp/black-clover-source"
        assert overridden[0]["canonical"] == "/tmp/black-clover-canonical"
        os.environ["MEDIA_SORT_ALIAS_KEYS"] = "black-clover-s02,tensei-kizoku-s03"
        try:
            MODULE.specs_for_run()
        except ValueError as exc:
            assert "exactly one selected alias key" in str(exc)
        else:
            raise AssertionError("multiple-key source override should be rejected")
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        canonical_tensei = root / "Tensei Kizoku S03 [11of_w0]=check"
        source_tensei = root / "Tensei Kizoku S01 [36-36of_w0]"
        write(canonical_tensei / "[Judas] Tensei Kizoku - S03E12.mkv", 180)
        write(source_tensei / "[ASW] Tensei Kizoku, Kantei Skill de Nariagaru - 36 [1080p].mkv", 500)
        write(source_tensei / "[SubsPlease] Tensei Kizoku, Kantei Skill de Nariagaru - 36 (480p).mkv", 400)

        canonical_chiramune = root / "Chitose-kun wa Ramune Bin no Naka, Chiramune S01 [22of_w0]=check"
        source_chiramune = root / "Chiramune S01 [23-23of_w0]"
        write(canonical_chiramune / "[ASW] Chitose-kun wa Ramune Bin no Naka - 23 [1080p].mkv", 300)
        write(source_chiramune / "[Judas] Chiramune - S01E23.mkv", 350)

        canonical_kikansha = root / "Kikansha no Mahou wa Tokubetsu desu S02 [10of_w0]=check"
        source_kikansha = root / "Kikansha no Mahou wa Tokubetsu desu S01 [23-23of_w0]"
        write(canonical_kikansha / "[Judas] Kikansha no Mahou - S02E11.mkv", 600)
        write(source_kikansha / "[ASW] Kikansha no Mahou wa Tokubetsu desu - 23 [1080p].mkv", 300)
        write(source_kikansha / "[SubsPlease] Kikansha no Mahou wa Tokubetsu desu - 23 (480p).mkv", 400)

        specs = (
            {"key": "tensei", "season": 3, "total": 12, "display": "Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World", "source": str(source_tensei), "canonical": str(canonical_tensei)},
            {"key": "chiramune", "season": 1, "total": 24, "display": "Chiramune", "source": str(source_chiramune), "canonical": str(canonical_chiramune)},
            {"key": "kikansha", "season": 2, "total": 12, "display": "Kikansha no Mahou", "source": str(source_kikansha), "canonical": str(canonical_kikansha)},
        )
        plan = MODULE.build_plan(specs, qbt_infos=[])
        tensei, chiramune, kikansha = plan["records"]
        assert tensei["episodes"] == [12]
        assert Path(tensei["keepers"][0]["path"]).name.startswith("[SubsPlease]")
        assert len(tensei["losers"]) == 2 and len(tensei["moves"]) == 1
        assert "12-12of12Ew0" in Path(tensei["destination"]).name
        assert chiramune["episodes"] == [23]
        assert Path(chiramune["keepers"][0]["path"]).name.startswith("[ASW]")
        assert len(chiramune["losers"]) == 1 and not chiramune["moves"]
        assert "23-23of24Ew0" in Path(chiramune["destination"]).name
        assert kikansha["episodes"] == [11]
        assert Path(kikansha["keepers"][0]["path"]).name.startswith("[ASW]")
        assert len(kikansha["losers"]) == 2 and len(kikansha["moves"]) == 1
        assert "11-11of12Ew0" in Path(kikansha["destination"]).name

        canonical_black_clover = root / "Black Clover S02 2026 [-9,11,179-180of_w0]=check"
        source_black_clover = root / "Black Clover S01 [181-182of_w0]"
        for episode in range(171, 181):
            write(canonical_black_clover / f"[SubsPlease] Black Clover - {episode} (480p).mkv", 200)
        write(canonical_black_clover / "[Judas] Black Clover - S02E09.mkv", 500)
        write(canonical_black_clover / "[Judas] Black Clover - S02E11.mkv", 600)
        write(source_black_clover / "[SubsPlease] Black Clover - 181 (480p).mkv", 210)
        write(source_black_clover / "[SubsPlease] Black Clover - 182 (480p).mkv", 220)
        black_clover_spec = {
            "key": "black-clover-s02",
            "season": 2,
            "total": 12,
            "display": "Black Clover",
            "source": str(source_black_clover),
            "canonical": str(canonical_black_clover),
        }
        black_clover = MODULE.build_plan((black_clover_spec,), qbt_infos=[])["records"][0]
        assert black_clover["episodes"] == list(range(1, 13))
        assert Path(black_clover["destination"]).name == "Black Clover S02 2026 [12Ew0]=check"
        assert [Path(item["path"]).name for item in black_clover["keepers"] if item["episode"] == 11] == [
            "[SubsPlease] Black Clover - 181 (480p).mkv"
        ]
        assert [Path(item["path"]).name for item in black_clover["keepers"] if item["episode"] == 12] == [
            "[SubsPlease] Black Clover - 182 (480p).mkv"
        ]
        assert [Path(item["path"]).name for item in black_clover["losers"]] == [
            "[Judas] Black Clover - S02E11.mkv"
        ]
        assert len(black_clover["moves"]) == 2
        for move in black_clover["moves"]:
            Path(move["source"]).rename(Path(move["destination"]))
            black_clover["completed_moves"].append(move["source"])
        for loser in black_clover["losers"]:
            Path(loser["path"]).unlink()
            black_clover["completed_deletes"].append(loser["path"])
        canonical_black_clover.rename(Path(black_clover["destination"]))
        black_clover["renamed"] = True
        source_black_clover.rmdir()
        black_clover["source_removed"] = True
        assert MODULE.current_file_path(
            black_clover, Path(black_clover["keepers"][0]["path"])
        ) == Path(black_clover["destination"]) / "[SubsPlease] Black Clover - 181 (480p).mkv"
        MODULE.current_matches(black_clover)

        prince_spec = next(spec for spec in MODULE.SPECS if spec["key"] == "prince-tennis-u17-final-s05")
        assert prince_spec["season"] == 5 and prince_spec["total"] == 13
        prince_canonical = root / "prince-canonical" / "The Prince of Tennis II U-17 Final S05 [11of_w0]=check"
        prince_source = root / "prince-source" / "The Prince of Tennis II U-17 Final S01 [12-13of_w0]"
        prince_destination_root = root / "prince-final"
        prince_destination_root.mkdir()
        for episode in range(1, 12):
            write(prince_canonical / f"[SubsPlease] Prince of Tennis II - {episode:02d} (480p).mkv", 200 + episode)
        write(prince_source / "[ASW] Prince of Tennis II - 12 [1080p].mkv", 212)
        write(prince_source / "[SubsPlease] Prince of Tennis II - 13 (480p).mkv", 213)
        prince_fixture = {
            **prince_spec,
            "source": str(prince_source),
            "canonical": str(prince_canonical),
            "destination_root": str(prince_destination_root),
            "destination_base": "Shin Tennis no Ouji-sama, The Prince of Tennis II U-17 Final S05 2026",
            "destination_suffix": "",
        }
        prince_plan = MODULE.build_plan((prince_fixture,), qbt_infos=[])["records"][0]
        assert prince_plan["episodes"] == list(range(1, 14))
        assert len(prince_plan["moves"]) == 2 and not prince_plan["losers"]
        assert Path(prince_plan["destination"]).name == (
            "Shin Tennis no Ouji-sama, The Prince of Tennis II U-17 Final S05 2026 [13Ew0]"
        )
        assert [Path(item["path"]).name for item in prince_plan["keepers"] if item["episode"] == 12] == [
            "[ASW] Prince of Tennis II - 12 [1080p].mkv"
        ]
        assert [Path(item["path"]).name for item in prince_plan["keepers"] if item["episode"] == 13] == [
            "[SubsPlease] Prince of Tennis II - 13 (480p).mkv"
        ]
        prince_plan["verified_keepers"] = {
            item["path"]: item["sha256"] for item in prince_plan["keepers"]
        }
        old_plan_path = MODULE.PLAN
        old_qbt_client = MODULE.sorter.QbtClient
        prince_apply_plan = root / "prince-apply-plan.json"

        class EmptyQbtClient:
            def info(self):
                return []

        try:
            MODULE.PLAN = prince_apply_plan
            MODULE.sorter.QbtClient = EmptyQbtClient
            MODULE.atomic_json(
                prince_apply_plan,
                {"version": 1, "verified_keepers": prince_plan["verified_keepers"], "records": [prince_plan]},
            )
            PIN_CALLS.clear()
            MODULE.apply()
            assert not prince_source.exists()
            assert not prince_canonical.exists()
            assert len(list(MODULE.sorter.iter_videos(Path(prince_plan["destination"])))) == 13
            assert (
                [
                    prince_source / "[ASW] Prince of Tennis II - 12 [1080p].mkv",
                    prince_canonical / "[ASW] Prince of Tennis II - 12 [1080p].mkv",
                ],
                True,
            ) in PIN_CALLS
            assert ([prince_canonical, Path(prince_plan["destination"])], True) in PIN_CALLS
            assert ([prince_source], True) in PIN_CALLS
        finally:
            MODULE.PLAN = old_plan_path
            MODULE.sorter.QbtClient = old_qbt_client

        short_judas = root / "[Judas] Tensei Kizoku - S03E12.mkv"
        eligible = root / "[Judas] Tensei Kizoku Kantei Skill de Nariagaru As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World S03E12.mkv"
        small_preferred = root / "[SubsPlease] Tensei Kizoku - 36.mkv"
        write(short_judas, 1)
        write(eligible, 90)
        write(small_preferred, 100)
        assert MODULE.choose_keeper([short_judas, small_preferred], specs[0]["display"])[0] == small_preferred
        assert MODULE.choose_keeper([eligible, small_preferred], specs[0]["display"])[0] == eligible

        marker_folder = root / "Sample S01 2026 [3of_w0]=check"
        for episode in range(1, 4):
            write(marker_folder / f"[ASW] Sample - {episode:02d} [1080p].mkv", 100 + episode)
        marker_plan = MODULE.build_marker_plan(
            marker_folder, season=1, total=3, focus_episode=3, qbt_infos=[],
        )
        assert marker_plan["destination"].endswith("Sample S01 2026 [3Ew0]=check")
        assert marker_plan["focus"]["episode"] == 3

        from unittest.mock import patch
        import media_integrity_gate as gate

        cached = Path(marker_plan["focus"]["path"])
        digest = MODULE.file_hash(cached)
        profile = "test-profile"
        with patch.object(gate, "ROOT", root), patch.object(gate, "decode_profile", return_value=profile):
            with sqlite3.connect(root / "receipts.sqlite") as db:
                gate.ensure_receipt_schema(db)
                size = cached.stat().st_size
                receipt = dict(sha256=digest, size=size, decode_profile=profile, decode_exit=0,
                               probe={"streams": [{"codec_type": "video"}]})
                db.execute("INSERT INTO receipts VALUES (?,?,?)", (digest, size, json.dumps(receipt)))
                gate.remember_file_identity(db, cached, cached.stat(), digest)
            with patch.object(MODULE, "file_hash", wraps=MODULE.file_hash) as reads:
                assert MODULE.build_marker_plan(marker_folder, 1, 3, 3, []) == marker_plan
                assert reads.call_count == 2 and all(call.args[0] != cached for call in reads.call_args_list)
                stamp = cached.stat().st_mtime_ns + 2_000_000_000
                os.utime(cached, ns=(stamp, stamp))
                reads.reset_mock()
                MODULE.build_marker_plan(marker_folder, 1, 3, 3, [])
                assert reads.call_count == 3

        marker_with_extras = root / "Sample Extras S01 2026 [3of_w0]=check"
        for episode in range(1, 4):
            write(marker_with_extras / f"[ASW] Sample Extras - {episode:02d} [1080p].mkv", 200 + episode)
        extra_video = write(marker_with_extras / "Extras" / "Sample Extras - Music Clip.mkv", 800)
        extras_plan = MODULE.build_marker_plan(
            marker_with_extras, season=1, total=3, focus_episode=3, qbt_infos=[],
        )
        previous_marker_plan_path = MODULE.MARKER_PLAN
        previous_marker_qbt_client = MODULE.sorter.QbtClient
        previous_mount_preflight = MODULE.sorter.preflight_media_paths

        class EmptyMarkerPlanQbt:
            def info(self):
                return []

        try:
            MODULE.MARKER_PLAN = root / "extras-marker-plan.json"
            MODULE.sorter.QbtClient = EmptyMarkerPlanQbt
            MODULE.sorter.preflight_media_paths = lambda *_args, **_kwargs: []
            assert MODULE.main([
                "reconcile_anime_alias_folders.py", "marker-plan", str(marker_with_extras), "1", "3", "3",
            ]) == 0
        finally:
            MODULE.MARKER_PLAN = previous_marker_plan_path
            MODULE.sorter.QbtClient = previous_marker_qbt_client
            MODULE.sorter.preflight_media_paths = previous_mount_preflight
        assert [item["episode"] for item in extras_plan["keepers"]] == [1, 2, 3]
        assert extras_plan["preserved_extras"] == [
            next(item for item in extras_plan["inventory"] if item["path"] == str(extra_video))
        ]

        duplicate_marker = root / "Sample Duplicate S01 2026 [1-1of_w0]=check"
        write(duplicate_marker / "[ASW] Sample Duplicate - 01 [1080p].mkv", 120)
        write(duplicate_marker / "[ASW] Sample Duplicate - 02 [1080p].mkv", 500)
        write(duplicate_marker / "[SubsPlease] Sample Duplicate - 02 (480p).mkv", 90)
        write(duplicate_marker / "[Judas] Sample Duplicate - S01E02.mkv", 600)
        duplicate_plan = MODULE.build_marker_plan(
            duplicate_marker, season=1, total=12, focus_episode=2, qbt_infos=[],
        )
        assert [item["episode"] for item in duplicate_plan["keepers"]] == [1, 2]
        assert Path(duplicate_plan["focus"]["path"]).name.startswith("[SubsPlease]")
        assert len(duplicate_plan["losers"]) == 2
        assert {Path(item["path"]).name for item in duplicate_plan["losers"]} == {
            "[ASW] Sample Duplicate - 02 [1080p].mkv",
            "[Judas] Sample Duplicate - S01E02.mkv",
        }
        assert duplicate_plan["destination"].endswith("Sample Duplicate S01 2026 [2of12Ew0]=check")

        marker_plan_path = root / "marker-plan.json"
        receipts_dir = root / "receipts"
        receipts_dir.mkdir()
        with sqlite3.connect(receipts_dir / "receipts.sqlite") as connection:
            connection.execute("CREATE TABLE receipts (hash TEXT PRIMARY KEY, result TEXT NOT NULL)")
            for item in duplicate_plan["keepers"]:
                result = {"probe": {"streams": [{"codec_type": "subtitle", "tags": {"language": "eng"}}]}}
                connection.execute(
                    "INSERT INTO receipts (hash, result) VALUES (?, ?)",
                    (item["sha256"], json.dumps(result)),
                )
        old_marker_plan = MODULE.MARKER_PLAN
        old_verify_media_integrity = MODULE.verify_media_integrity
        old_qbt_client = MODULE.sorter.QbtClient
        old_integrity_root = os.environ.get("MEDIA_INTEGRITY_ROOT")
        old_marker_clear_suffix = os.environ.get("MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX")
        old_hardsub_sample_path = os.environ.get("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH")
        old_hardsub_sample_seconds = os.environ.get("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS")

        class EmptyQbt:
            def info(self):
                return []

        try:
            MODULE.MARKER_PLAN = marker_plan_path
            MODULE.verify_media_integrity = lambda path: MODULE.file_hash(path)
            MODULE.sorter.QbtClient = EmptyQbt
            os.environ["MEDIA_INTEGRITY_ROOT"] = str(receipts_dir)
            MODULE.atomic_json(marker_plan_path, duplicate_plan)
            MODULE.verify_marker()
            MODULE.apply_marker()
            applied_plan = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            MODULE.current_marker_matches(applied_plan)
            final_folder = Path(applied_plan["destination"])
            assert final_folder.is_dir()
            assert len(MODULE.sorter.iter_videos(final_folder)) == 2
            assert not duplicate_marker.exists()

            staging_root = root / "_as-new"
            completed_root = root / "_as"
            staging_root.mkdir()
            completed_root.mkdir()
            promote_folder = staging_root / "Sample Promote S01 2026 [3of_w0]=check"
            for episode in range(1, 4):
                video = write(promote_folder / f"[ASW] Sample Promote - {episode:02d}.mkv", 300 + episode)
                with sqlite3.connect(receipts_dir / "receipts.sqlite") as connection:
                    connection.execute(
                        "INSERT OR REPLACE INTO receipts (hash, result) VALUES (?, ?)",
                        (MODULE.file_hash(video), json.dumps({"probe": {"streams": [
                            {"codec_type": "subtitle", "tags": {"language": "eng"}},
                        ]}})),
                    )
            old_destination_root = os.environ.get("MEDIA_SORT_MARKER_DESTINATION_ROOT")
            old_destination_base = os.environ.get("MEDIA_SORT_MARKER_DESTINATION_BASE")
            try:
                os.environ["MEDIA_SORT_MARKER_DESTINATION_ROOT"] = str(completed_root)
                os.environ["MEDIA_SORT_MARKER_DESTINATION_BASE"] = "Sample English, Sample Japanese, SampleAlias S01 2026"
                assert MODULE.main([
                    "reconcile_anime_alias_folders.py", "marker-plan",
                    str(promote_folder), "1", "3", "3",
                ]) == 0
                promote_plan = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            finally:
                if old_destination_root is None:
                    os.environ.pop("MEDIA_SORT_MARKER_DESTINATION_ROOT", None)
                else:
                    os.environ["MEDIA_SORT_MARKER_DESTINATION_ROOT"] = old_destination_root
                if old_destination_base is None:
                    os.environ.pop("MEDIA_SORT_MARKER_DESTINATION_BASE", None)
                else:
                    os.environ["MEDIA_SORT_MARKER_DESTINATION_BASE"] = old_destination_base
            assert Path(promote_plan["destination"]).parent == completed_root
            assert Path(promote_plan["destination"]).name == "Sample English, Sample Japanese, SampleAlias S01 2026 [3Ew0]=check"
            MODULE.atomic_json(marker_plan_path, promote_plan)
            MODULE.verify_marker()
            promote_destination = Path(promote_plan["destination"])
            promote_destination.mkdir()
            PIN_CALLS.clear()
            old_marker_matches = MODULE.current_marker_matches
            verification_pins = []

            def recording_marker_matches(plan, pinned=None):
                if pinned is not None:
                    assert pinned.active
                    verification_pins.append(pinned)
                return old_marker_matches(plan, pinned)

            MODULE.current_marker_matches = recording_marker_matches
            try:
                MODULE.apply_marker()
            except FileExistsError as exc:
                assert str(promote_destination) in str(exc)
            else:
                raise AssertionError("marker apply must refuse a destination created after planning")
            assert promote_folder.is_dir()
            assert promote_destination.is_dir() and not any(promote_destination.iterdir())
            assert PIN_CALLS and PIN_CALLS[-1] == ([promote_folder, promote_destination], True)
            promote_destination.rmdir()
            try:
                MODULE.apply_marker()
                assert PIN_CALLS[-1] == ([promote_folder, promote_destination], True)
            finally:
                MODULE.current_marker_matches = old_marker_matches
            assert len(verification_pins) == 1 and not verification_pins[0].active
            MODULE.verify_marker()
            promoted = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            MODULE.current_marker_matches(promoted)
            assert Path(promoted["destination"]).is_dir()
            assert len(promoted["verified_keepers"]) == 3
            assert Path(promoted["destination"]).parent == completed_root
            assert not promote_folder.exists()

            raw_marker = root / "Sample Raw S01 2026 [-2of3Ew0]=check=raw"
            raw_e01 = write(raw_marker / "Sample.Raw.S01E01.720p-MeGusta.mkv", 130)
            raw_e02 = write(raw_marker / "Sample.Raw.S01E02.1080p-ToonsHub.mkv", 140)
            raw_plan = MODULE.build_marker_plan(
                raw_marker, season=1, total=3, focus_episode=2, qbt_infos=[],
            )
            assert raw_plan["destination"].endswith("Sample Raw S01 2026 [2of3Ew0]=check=raw")
            assert raw_plan["allow_missing_english_subtitles"] is True
            assert raw_plan["losers"] == []
            with sqlite3.connect(receipts_dir / "receipts.sqlite") as connection:
                connection.executemany(
                    "INSERT INTO receipts (hash, result) VALUES (?, ?)",
                    [
                        (MODULE.file_hash(raw_e01), json.dumps({"probe": {"streams": [
                            {"codec_type": "subtitle", "tags": {"language": "eng"}},
                        ]}})),
                        (MODULE.file_hash(raw_e02), json.dumps({"probe": {"streams": []}})),
                    ],
                )
            MODULE.atomic_json(marker_plan_path, raw_plan)
            MODULE.verify_marker()
            MODULE.apply_marker()
            raw_applied = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            MODULE.current_marker_matches(raw_applied)
            assert Path(raw_applied["destination"]).is_dir()
            assert [item["episode"] for item in raw_applied["missing_english_subtitles"]] == [2]

            hardsub_marker = root / "Sample Hardsub S01 2026 [2of_w0]=check"
            hardsub_e01 = write(hardsub_marker / "[JacobSwaggedUp] Sample Hardsub S01E01.mp4", 150)
            write(hardsub_marker / "[JacobSwaggedUp] Sample Hardsub S01E02.mp4", 160)
            os.environ["MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX"] = "1"
            hardsub_plan = MODULE.build_marker_plan(
                hardsub_marker, season=1, total=2, focus_episode=2, qbt_infos=[],
            )
            with sqlite3.connect(receipts_dir / "receipts.sqlite") as connection:
                for item in hardsub_plan["keepers"]:
                    connection.execute(
                        "INSERT OR REPLACE INTO receipts (hash, result) VALUES (?, ?)",
                        (item["sha256"], json.dumps({"probe": {"streams": []}})),
                    )
            MODULE.atomic_json(marker_plan_path, hardsub_plan)
            os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH"] = str(hardsub_e01)
            os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS"] = "210"
            MODULE.verify_marker()
            MODULE.apply_marker()
            hardsub_applied = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            MODULE.current_marker_matches(hardsub_applied)
            hardsub_final = Path(hardsub_applied["destination"])
            assert hardsub_final.is_dir()
            assert hardsub_final.name.endswith("[2Ew0]")
            assert len(hardsub_applied["verified_hardsubs"]) == 2
            assert hardsub_applied["missing_english_subtitles"] == []
            if old_hardsub_sample_path is None:
                os.environ.pop("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH", None)
            else:
                os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH"] = old_hardsub_sample_path
            if old_hardsub_sample_seconds is None:
                os.environ.pop("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS", None)
            else:
                os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS"] = old_hardsub_sample_seconds

            with sqlite3.connect(receipts_dir / "receipts.sqlite") as connection:
                for item in extras_plan["keepers"] + extras_plan["preserved_extras"]:
                    streams = [] if item.get("episode") is None else [
                        {"codec_type": "subtitle", "tags": {"language": "eng"}},
                    ]
                    connection.execute(
                        "INSERT OR REPLACE INTO receipts (hash, result) VALUES (?, ?)",
                        (item["sha256"], json.dumps({"probe": {"streams": streams}})),
                    )
            MODULE.atomic_json(marker_plan_path, extras_plan)
            MODULE.verify_marker()
            MODULE.apply_marker()
            extras_applied = json.loads(marker_plan_path.read_text(encoding="utf-8"))
            MODULE.current_marker_matches(extras_applied)
            extras_final = Path(extras_applied["destination"])
            assert extras_final.is_dir()
            assert (extras_final / "Extras" / extra_video.name).is_file()
            assert len(MODULE.sorter.iter_videos(extras_final)) == 4
        finally:
            MODULE.MARKER_PLAN = old_marker_plan
            MODULE.verify_media_integrity = old_verify_media_integrity
            MODULE.sorter.QbtClient = old_qbt_client
            if old_integrity_root is None:
                os.environ.pop("MEDIA_INTEGRITY_ROOT", None)
            else:
                os.environ["MEDIA_INTEGRITY_ROOT"] = old_integrity_root
            if old_marker_clear_suffix is None:
                os.environ.pop("MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX", None)
            else:
                os.environ["MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX"] = old_marker_clear_suffix
            if old_hardsub_sample_path is None:
                os.environ.pop("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH", None)
            else:
                os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH"] = old_hardsub_sample_path
            if old_hardsub_sample_seconds is None:
                os.environ.pop("MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS", None)
            else:
                os.environ["MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS"] = old_hardsub_sample_seconds

        psyren = root / "PSYREN S01 2026 [6-6,9of_w0]=check=raw"
        for episode in range(1, 9):
            write(psyren / f"[ASW] PSYREN - {episode:02d} [1080p].mkv", 100 + episode)
        write(psyren / "[ASW] PSYREN - 09 [1080p].mkv", 717)
        write(psyren / "[SubsPlease] PSYREN - 09 (480p).mkv", 205)
        write(psyren / "[Judas] PSYREN - S01E09.mkv", 755)
        unknown_args = MODULE.parse_marker_plan_args(
            ["reconcile_anime_alias_folders.py", "marker-plan", str(psyren), "1", "unknown", "9"]
        )
        old_clear_status = os.environ.get("MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX")
        try:
            os.environ["MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX"] = "1"
            psyren_plan = MODULE.build_marker_plan(*unknown_args, qbt_infos=[])
        finally:
            if old_clear_status is None:
                os.environ.pop("MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX", None)
            else:
                os.environ["MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX"] = old_clear_status
        assert psyren_plan["total"] is None
        assert Path(psyren_plan["destination"]).name == "PSYREN S01 2026 [9of_w0]"
        assert Path(psyren_plan["focus"]["path"]).name.startswith("[SubsPlease]")
        assert len(psyren_plan["losers"]) == 2

        partial_marker = root / "Sample Partial S01 2026 [-11of12Ew0]=check"
        for episode in range(1, 12):
            write(partial_marker / f"[ASW] Sample Partial - {episode:02d} [1080p].mkv", 200 + episode)
        marker_args = MODULE.parse_marker_plan_args(
            ["reconcile_anime_alias_folders.py", "marker-plan", str(partial_marker), "1", "12", "11"]
        )
        partial_plan = MODULE.build_marker_plan(*marker_args, qbt_infos=[])
        assert partial_plan["destination"].endswith("Sample Partial S01 2026 [11of12Ew0]=check")
        assert partial_plan["focus"]["episode"] == 11

        shared_root = root / "shared-staging"
        unrelated_episode = partial_marker / "[ASW] Sample Partial - 01 [1080p].mkv"
        unrelated_qbt = {
            "hash": "shared-torrent",
            "content_path": str(shared_root),
            "files": [{"name": "Different Show/Episode.mkv", "priority": 1}],
        }
        assert not MODULE.qbt_owns_path(unrelated_qbt, unrelated_episode)
        exact_qbt = {
            "hash": "exact-torrent",
            "content_path": str(partial_marker),
            "files": [{"name": unrelated_episode.name, "priority": 1}],
        }
        assert MODULE.qbt_owns_path(exact_qbt, unrelated_episode)

        class ManifestClient:
            def files(self, torrent_hash):
                assert torrent_hash == "shared", "disjoint torrent manifest requested"
                return [{"name": unrelated_episode.name, "priority": 1}]

        client = ManifestClient()
        disjoint = {"hash": "other", "content_path": str(shared_root)}
        assert not MODULE.qbt_owns_path(disjoint, unrelated_episode, client)
        alias = root / "season-link"
        alias.symlink_to(partial_marker, target_is_directory=True)
        shared = {"hash": "shared", "content_path": str(alias)}
        assert MODULE.qbt_owns_path(shared, unrelated_episode, client)
        assert not MODULE.qbt_owns_path(shared, partial_marker / "other.mkv", client)

        restart_root = root / "restart"
        restart_single = restart_root / "_as-new" / "Mahou Shoujo Ikusei Keikaku restart, Magical Girl Raising Project restart S01 2026 [12of_w0]=check"
        restart_single_final_root = restart_root / "_as"
        restart_single_final_root.mkdir(parents=True)
        for episode in range(1, 13):
            write(
                restart_single / f"MAGICAL.GIRL.RAISING.PROJECT.restart.S01E{episode:02d}.ESub-ToonsHub.mkv",
                300 + episode,
            )
        restart_single_spec = {
            "key": "magical-girl-raising-project-restart-s02-single",
            "season": 2,
            "release_season": 1,
            "total": 12,
            "verify_all_episodes": True,
            "allow_singletons": True,
            "display": "Magical Girl Raising Project Restart, Mahou Shoujo Ikusei Keikaku Restart",
            "source": str(restart_single),
            "canonical": str(restart_single),
            "destination_root": str(restart_single_final_root),
            "destination_base": "Magical Girl Raising Project Restart, Mahou Shoujo Ikusei Keikaku Restart S02 2026",
            "destination_suffix": "",
        }
        restart_single_plan = MODULE.build_plan((restart_single_spec,), qbt_infos=[])["records"][0]
        assert restart_single_plan["episodes"] == list(range(1, 13))
        assert len(restart_single_plan["keepers"]) == 12
        assert restart_single_plan["losers"] == []
        assert restart_single_plan["moves"] == []
        assert Path(restart_single_plan["destination"]) == (
            restart_single_final_root / "Magical Girl Raising Project Restart, Mahou Shoujo Ikusei Keikaku Restart S02 2026 [12Ew0]"
        )
        restart_single_plan_path = root / "restart-single-plan.json"
        restart_single_receipts = root / "restart-single-receipts"
        restart_single_receipts.mkdir()
        with sqlite3.connect(restart_single_receipts / "receipts.sqlite") as connection:
            connection.execute("CREATE TABLE receipts (hash TEXT PRIMARY KEY, result TEXT NOT NULL)")
            for item in restart_single_plan["keepers"]:
                connection.execute(
                    "INSERT INTO receipts (hash, result) VALUES (?, ?)",
                    (
                        item["sha256"],
                        json.dumps({"probe": {"streams": []}}),
                    ),
                )
        old_single_plan = MODULE.PLAN
        old_single_integrity = MODULE.verify_media_integrity
        old_single_qbt = MODULE.sorter.QbtClient
        old_single_integrity_root = os.environ.get("MEDIA_INTEGRITY_ROOT")
        old_single_hardsub_path = os.environ.get("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH")
        old_single_hardsub_seconds = os.environ.get("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS")

        class EmptyRestartSingleQbt:
            def info(self):
                return []

        try:
            MODULE.PLAN = restart_single_plan_path
            MODULE.verify_media_integrity = lambda path: MODULE.file_hash(path)
            MODULE.sorter.QbtClient = EmptyRestartSingleQbt
            os.environ["MEDIA_INTEGRITY_ROOT"] = str(restart_single_receipts)
            os.environ["MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH"] = restart_single_plan["keepers"][0]["path"]
            os.environ["MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS"] = "60"
            MODULE.atomic_json(
                restart_single_plan_path,
                {"version": 1, "verified_keepers": {}, "applied": False, "records": [restart_single_plan]},
            )
            MODULE.verify()
            MODULE.apply()
            applied_single_plan = MODULE.load_plan()
            applied_single = applied_single_plan["records"][0]
            MODULE.current_matches(applied_single)
            restart_single_final = Path(applied_single["destination"])
            assert restart_single_final.is_dir()
            assert len(MODULE.sorter.iter_videos(restart_single_final)) == 12
            assert not restart_single.exists()
            assert applied_single["completed_deletes"] == []
            assert len(applied_single_plan["verified_hardsubs"]) == 12
        finally:
            MODULE.PLAN = old_single_plan
            MODULE.verify_media_integrity = old_single_integrity
            MODULE.sorter.QbtClient = old_single_qbt
            if old_single_integrity_root is None:
                os.environ.pop("MEDIA_INTEGRITY_ROOT", None)
            else:
                os.environ["MEDIA_INTEGRITY_ROOT"] = old_single_integrity_root
            if old_single_hardsub_path is None:
                os.environ.pop("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH", None)
            else:
                os.environ["MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH"] = old_single_hardsub_path
            if old_single_hardsub_seconds is None:
                os.environ.pop("MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS", None)
            else:
                os.environ["MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS"] = old_single_hardsub_seconds

        restart_canonical = restart_root / "_as-new" / "Magical Girl Raising Project Restart S01 2026 [12of_w0]=check"
        restart_source = restart_root / "_as-new" / "Magical Girl Raising Project Restart S01 2026 [10of_w0]=check"
        restart_final_root = restart_root / "_as"
        restart_final_root.mkdir(parents=True, exist_ok=True)
        for episode in range(1, 13):
            name = f"[Other] Magical Girl Raising Project Restart S01E{episode:02d}.mkv"
            write(restart_canonical / name, 100 + episode)
            if episode <= 11:
                write(restart_source / name, 100 + episode)
            if 6 <= episode <= 11:
                write(
                    restart_source / f"[ToonsHub] Magical Girl Raising Project Restart S01E{episode:02d} MSubs.mkv",
                    500 + episode,
                )
        restart_spec = {
            "key": "magical-girl-raising-project-restart-s02",
            "season": 2,
            "release_season": 1,
            "total": 12,
            "verify_all_episodes": True,
            "display": "Magical Girl Raising Project Restart",
            "source": str(restart_source),
            "canonical": str(restart_canonical),
            "destination_root": str(restart_final_root),
            "destination_base": "Magical Girl Raising Project Restart S02 2026",
            "destination_suffix": "",
        }
        assert MODULE.episode_for(
            restart_canonical / "Magical Girl Raising Project Restart S01E12.mkv",
            2,
            release_season=1,
        ) == 12
        restart_plan = MODULE.build_plan((restart_spec,), qbt_infos=[])["records"][0]
        assert restart_plan["episodes"] == list(range(1, 13))
        assert len(restart_plan["keepers"]) == 12
        assert len(restart_plan["losers"]) == 17
        assert restart_plan["moves"] == []
        assert all(Path(item["path"]).parent == restart_canonical for item in restart_plan["keepers"])
        assert Path(restart_plan["destination"]) == (
            restart_final_root / "Magical Girl Raising Project Restart S02 2026 [12Ew0]"
        )
        restart_plan_path = root / "restart-plan.json"
        restart_receipts = root / "restart-receipts"
        restart_receipts.mkdir()
        with sqlite3.connect(restart_receipts / "receipts.sqlite") as connection:
            connection.execute("CREATE TABLE receipts (hash TEXT PRIMARY KEY, result TEXT NOT NULL)")
            for item in restart_plan["keepers"]:
                connection.execute(
                    "INSERT INTO receipts (hash, result) VALUES (?, ?)",
                    (
                        item["sha256"],
                        json.dumps({"probe": {"streams": [
                            {"codec_type": "subtitle", "tags": {"language": "eng"}},
                        ]}}),
                    ),
                )
        old_restart_plan = MODULE.PLAN
        old_restart_verify = MODULE.verify_media_integrity
        old_restart_qbt = MODULE.sorter.QbtClient
        old_restart_integrity_root = os.environ.get("MEDIA_INTEGRITY_ROOT")

        class EmptyRestartQbt:
            def info(self):
                return []

        try:
            MODULE.PLAN = restart_plan_path
            MODULE.verify_media_integrity = lambda path: MODULE.file_hash(path)
            MODULE.sorter.QbtClient = EmptyRestartQbt
            os.environ["MEDIA_INTEGRITY_ROOT"] = str(restart_receipts)
            MODULE.atomic_json(restart_plan_path, {"version": 1, "verified_keepers": {}, "applied": False, "records": [restart_plan]})
            MODULE.verify()
            MODULE.apply()
            applied_restart = MODULE.load_plan()["records"][0]
            MODULE.current_matches(applied_restart)
            restart_final = Path(applied_restart["destination"])
            assert restart_final.is_dir()
            assert len(MODULE.sorter.iter_videos(restart_final)) == 12
            assert not restart_canonical.exists() and not restart_source.exists()
            assert len(applied_restart["completed_deletes"]) == 17
        finally:
            MODULE.PLAN = old_restart_plan
            MODULE.verify_media_integrity = old_restart_verify
            MODULE.sorter.QbtClient = old_restart_qbt
            if old_restart_integrity_root is None:
                os.environ.pop("MEDIA_INTEGRITY_ROOT", None)
            else:
                os.environ["MEDIA_INTEGRITY_ROOT"] = old_restart_integrity_root


if __name__ == "__main__":
    main()
